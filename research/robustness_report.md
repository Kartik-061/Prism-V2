# Prism-V2 Phase 6B Quantitative Robustness & Adversarial Stress-Test Report

- **Generated:** 2026-12-27 14:35:29 IST
- **Rule Lock:** Production Prism-V2 rules untouched (+/-5% band, +10% LTCG trim, 25/15/15/12.5/7.5/25, >= Rs.5,000 gate).
- **Methodology Disclosure:** Thresholds and results were committed together, so this is not pre-registered.
- **Engine Integrity:** Executed directly via `prism_v2.backtest_audit.engine.run_backtest`, `benchmarks.simulate_tri_benchmark`, `tax_ledger.SqliteTaxLedger`, and `rebalancer.plan_rebalance` (zero shadow math).
- **History Tag Disclosure:** All pre-listing 2011-2024 comparisons contain backward return-chained `[PROXY_HISTORY]` data (`SILVERBEES` pre-2022-02-04, `LIQUIDCASE` pre-2024-01-17, `GILT5YBEES` pre-2021-04-07). In `LIQUIDCASE`, NSE's `Nifty 1D Rate Index` omitted 2020-01-28..2020-08-12 COVID dates: native `HistoricalDataStore` bridges `135` `>10d` outage dates automatically and this research harness additionally bridges minor NSE calendar gaps (`202` dates total) via exact endpoint accrual so all crisis sessions remain aligned.

## Data Integrity Audit: Native Store (`>10d` Bridge) vs Full Calendar Bridge

| Strategy / Benchmark | Window | Origin | Pre XIRR | After XIRR | TWR CAGR | Max DD | Ann Vol | Pre Sharpe | After-TWR Sharpe | After-XIRR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Native HistoricalDataStore Default LIQUIDCASE (135 >10d Gaps Bridged) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.91% | 11.95% | 11.81% | -20.15% | 9.57% | 0.56 | 0.45 | 0.57 | Rs.968,186 | Rs.10,588,176 |
| PROXY2011 Default LIQUIDCASE (5% Band + Trim + Harv) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.91% | 11.95% | 11.90% | -20.19% | 9.54% | 0.57 | 0.47 | 0.57 | Rs.967,685 | Rs.10,591,543 |

## Six-Part Audit Scorecard

Thresholds and results were committed together, so this is not pre-registered.

| Check | Pass Threshold | Observed Result | Verdict |
|---|---|---|---|
| **1. Truncation / Zero Lookahead** | 0 mismatches across PIT SIP & March harvest dates | 0 mismatches (25 SIP + 16 Harv) | **PASS** |
| **2. Calendar Jitter Spread (2011-2026)** | After-Tax XIRR spread <= 0.50% AND Max DD spread <= 1.50% | XIRR 0.12%, DD 0.17% | **PASS** |
| **3. Friction Resilience 3x (2011-2026)** | 3x After-Tax XIRR drop <= 0.40%/yr vs 1x (Default & Gilt10) | Def -0.13%/yr, Gilt10 -0.13%/yr | **PASS** |
| **4. Simple Baseline Justification (2011-2026)** | Default beats NIFTY50_TRI & 75/25 on After-Tax Sharpe AND Max DD | Def(0.47/-20.19%) vs N50(0.22/-38.28%) vs 75/25(0.18/-27.32%) | **PASS** |
| **5. Rolling 5Y Cohort Resilience** | Beat NIFTY50_TRI Sharpe >= 75%, Worst XIRR > +4.0%, Worst DD > -22.0% | Win Pre/After=94.6%/88.5%, Worst XIRR=4.17%, DD=-22.33% | **FAIL** |
| **6. Monte Carlo Tail Risk (15Y, 10k paths)** | >= 95% paths Max DD > -25.0% AND < 1% deeper than -30.0% | Def: 90.51% > -25%, 1.75% < -30% | Gilt10: 90.05% > -25% | **FAIL** |

---

## Test 1 - Point-in-Time Truncation & Zero-Lookahead Verification

- **Truncated SIP Signal Bars Checked (`bars.loc[:d_t]`):** `25`
- **Truncated March Harvest Signal Bars Checked:** `16`
- **Ticket / Share / Cash / Tax Mismatches:** `0`
- **Backward-Chained Proxy Daily Return Invariance:**
  - `[PROXY_HISTORY]` `LIQUIDCASE.NS` (3232 overlapping index dates): max daily return diff = `3.178e-16` (seamed cleanly to `2024-01-17`)
  - `[PROXY_HISTORY]` `GILT5YBEES.NS` (2539 overlapping index dates): max daily return diff = `5.052e-16` (seamed cleanly to `2021-04-07`)
  - Seam overnight return `proxy_end -> live_start` (`SILVERBEES.NS`): `+0.2073%`
  - Seam overnight return `proxy_end -> live_start` (`LIQUIDCASE.NS`): `+0.0182%`
  - Seam overnight return `proxy_end -> live_start` (`GILT5YBEES.NS`): `+0.0806%`
- **Explicit Proxy Anchoring Disclosure:** `build_backward_chained_proxy` anchors price level backward from each ETF's first verified exchange close, preserving historical daily percentage returns cleanly (`<= 1e-11` drift) while scaling absolute price levels only (affecting share-lot granularity, not asset returns).

---

## Test 2 - Simple Baseline & Indian Benchmark Attribution

### 2A. Extended Window (`2011-03-29..2026-12-24`, Rs.20,000/mo SIP, `[PROXY_HISTORY]`)

| Strategy / Benchmark | Window | Origin | Pre XIRR | After XIRR | TWR CAGR | Max DD | Ann Vol | Pre Sharpe | After-TWR Sharpe | After-XIRR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| PROXY2011 Default LIQUIDCASE (5% Band + Trim + Harv) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.91% | 11.95% | 11.90% | -20.19% | 9.54% | 0.57 | 0.47 | 0.57 | Rs.967,685 | Rs.10,591,543 |
| PROXY2011 Gilt Split 10% (5% Band + Trim + Harv) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 13.02% | 12.04% | 12.14% | -20.35% | 9.63% | 0.59 | 0.48 | 0.57 | Rs.997,950 | Rs.10,675,690 |
| PROXY2011 Threshold 5% (No Trim + Harv) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.81% | 11.85% | 11.83% | -20.19% | 9.56% | 0.56 | 0.46 | 0.56 | Rs.952,280 | Rs.10,497,426 |
| PROXY2011 Band=0.98 Label-Only Ablation (0/190 Order Diffs, No Trim) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.81% | 11.85% | 11.83% | -20.19% | 9.56% | 0.56 | 0.46 | 0.56 | Rs.952,280 | Rs.10,497,426 |
| PROXY2011 75% NIFTY50_TRI + 25% LIQUIDCASE (5% Band + V2 Tax) | 2011-01-03..2026-12-24 | [PROXY_HISTORY] | 10.71% | 9.87% | 9.46% | -27.32% | 12.10% | 0.24 | 0.18 | 0.28 | Rs.705,076 | Rs.8,961,310 |
| PROXY2011 75% NIFTYBEES.NS + 25% LIQUIDCASE (ETF Diagnostic) | 2011-01-03..2026-12-24 | [PROXY_HISTORY] | 10.22% | 9.43% | 8.80% | -26.92% | 11.24% | 0.20 | 0.13 | 0.26 | Rs.644,419 | Rs.8,607,750 |
| PROXY2011 55% NIFTY50_TRI + 20% GOLDBEES + 25% LIQUIDCASE | 2011-01-03..2026-12-24 | [PROXY_HISTORY] | 11.07% | 10.21% | 9.98% | -20.31% | 9.46% | 0.37 | 0.28 | 0.39 | Rs.756,674 | Rs.9,239,886 |
| PROXY2011 Old V1 Equal-Weight (20%x5, 0% Debt, V2 Tax) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 15.09% | 14.15% | 13.61% | -24.63% | 13.42% | 0.53 | 0.46 | 0.57 | Rs.1,172,891 | Rs.12,959,234 |
| PROXY2011 Blind Fixed-Split (min=Rs.0, No Harvest) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 13.87% | 12.75% | 12.97% | -22.05% | 10.36% | 0.62 | 0.52 | 0.60 | Rs.1,227,471 | Rs.11,393,270 |
| PROXY2011 Blind Fixed-Split (min=Rs.0, +March Harvest) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 13.79% | 12.83% | 12.84% | -22.02% | 10.37% | 0.61 | 0.52 | 0.61 | Rs.1,057,399 | Rs.11,475,784 |
| PROXY2011 Blind Fixed-Split (min=Rs.5k/bkt, +March Harvest) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 13.71% | 12.75% | 12.62% | -21.96% | 10.25% | 0.60 | 0.50 | 0.61 | Rs.1,044,635 | Rs.11,391,094 |
| Benchmark: NIFTY50_TRI | 2011-03-29..2026-12-24 | EXCHANGE_OFFICIAL_TRI | 12.12% | 11.17% | 11.08% | -38.28% | 16.30% | 0.28 | 0.22 | 0.29 | Rs.888,799 | Rs.9,866,686 |
| Benchmark: NIFTYNEXT50_TRI | 2011-03-29..2026-12-24 | EXCHANGE_OFFICIAL_TRI | 14.39% | 13.35% | 13.57% | -40.35% | 17.97% | 0.39 | 0.34 | 0.38 | Rs.1,211,822 | Rs.12,031,210 |
| Benchmark: NIFTY500_TRI | 2011-03-29..2026-12-24 | EXCHANGE_OFFICIAL_TRI | 13.35% | 12.34% | 12.09% | -38.12% | 16.09% | 0.35 | 0.28 | 0.36 | Rs.1,054,823 | Rs.10,979,089 |
| Benchmark: NIFTYMIDCAP150_TRI | 2011-03-29..2026-12-24 | EXCHANGE_OFFICIAL_TRI | 17.64% | 16.49% | 16.07% | -43.05% | 17.27% | 0.55 | 0.49 | 0.58 | Rs.1,818,804 | Rs.16,095,411 |

### 2B. Unproxied Live ETF Window (`2024-01-17..2026-12-24`, Rs.20,000/mo, `LIVE_ETF`)

| Strategy / Benchmark | Window | Origin | Pre XIRR | After XIRR | TWR CAGR | Max DD | Ann Vol | Pre Sharpe | After-TWR Sharpe | After-XIRR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| LIVE Default LIQUIDCASE (5% Band + Trim + Harv) | 2024-01-17..2026-12-24 | LIVE_ETF | 10.27% | 8.87% | 13.42% | -15.29% | 11.35% | 0.61 | 0.49 | 0.21 | Rs.16,755 | Rs.821,138 |
| LIVE Gilt Split 10% (5% Band + Trim + Harv) | 2024-01-17..2026-12-24 | LIVE_ETF | 10.34% | 8.93% | 13.57% | -14.75% | 11.21% | 0.63 | 0.50 | 0.22 | Rs.16,950 | Rs.821,780 |
| LIVE Threshold 5% (No Trim + Harv) | 2024-01-17..2026-12-24 | LIVE_ETF | 10.27% | 8.87% | 13.42% | -15.29% | 11.35% | 0.61 | 0.49 | 0.21 | Rs.16,755 | Rs.821,138 |
| LIVE Band=0.98 Label-Only Ablation (0/190 Order Diffs, No Trim) | 2024-01-17..2026-12-24 | LIVE_ETF | 10.27% | 8.87% | 13.42% | -15.29% | 11.35% | 0.61 | 0.49 | 0.21 | Rs.16,755 | Rs.821,138 |
| LIVE 75% NIFTY50_TRI + 25% LIQUIDCASE (5% Band + V2 Tax) | 2024-01-17..2026-12-24 | LIVE_ETF | 4.61% | 4.02% | 6.65% | -11.36% | 10.19% | 0.01 | -0.04 | -0.24 | Rs.6,770 | Rs.764,678 |
| LIVE 75% NIFTYBEES.NS + 25% LIQUIDCASE (ETF Diagnostic) | 2024-01-17..2026-12-24 | LIVE_ETF | 4.26% | 3.67% | 5.74% | -11.24% | 9.33% | -0.08 | -0.14 | -0.30 | Rs.6,691 | Rs.760,758 |
| LIVE 55% NIFTY50_TRI + 20% GOLDBEES + 25% LIQUIDCASE | 2024-01-17..2026-12-24 | LIVE_ETF | 6.97% | 6.09% | 9.85% | -11.85% | 9.42% | 0.36 | 0.26 | -0.04 | Rs.10,237 | Rs.788,476 |
| LIVE Old V1 Equal-Weight (20%x5, 0% Debt, V2 Tax) | 2022-02-04..2026-12-24 | LIVE_ETF | 19.84% | 17.93% | 16.33% | -24.63% | 16.40% | 0.60 | 0.48 | 0.70 | Rs.82,573 | Rs.1,823,590 |
| LIVE Blind Fixed-Split (min=Rs.0, No Harvest) | 2024-01-17..2026-12-24 | LIVE_ETF | 9.82% | 8.68% | 13.49% | -17.24% | 12.65% | 0.55 | 0.46 | 0.17 | Rs.13,619 | Rs.818,889 |
| LIVE Blind Fixed-Split (min=Rs.0, +March Harvest) | 2024-01-17..2026-12-24 | LIVE_ETF | 9.75% | 8.57% | 13.43% | -17.29% | 12.65% | 0.55 | 0.45 | 0.16 | Rs.14,080 | Rs.817,580 |
| LIVE Blind Fixed-Split (min=Rs.5k/bkt, +March Harvest) | 2024-01-17..2026-12-24 | LIVE_ETF | 9.24% | 8.09% | 12.23% | -16.70% | 12.09% | 0.47 | 0.38 | 0.13 | Rs.13,759 | Rs.811,799 |
| Benchmark: NIFTY50_TRI | 2024-01-17..2026-12-24 | EXCHANGE_OFFICIAL_TRI | 4.48% | 4.28% | 7.14% | -15.35% | 13.51% | 0.05 | 0.03 | -0.16 | Rs.2,229 | Rs.767,721 |
| Benchmark: NIFTYNEXT50_TRI | 2024-01-17..2026-12-24 | EXCHANGE_OFFICIAL_TRI | 4.92% | 4.81% | 11.21% | -26.28% | 18.46% | 0.26 | 0.25 | -0.09 | Rs.1,274 | Rs.773,690 |
| Benchmark: NIFTY500_TRI | 2024-01-17..2026-12-24 | EXCHANGE_OFFICIAL_TRI | 4.70% | 4.54% | 8.14% | -18.47% | 14.41% | 0.11 | 0.10 | -0.14 | Rs.1,771 | Rs.770,700 |
| Benchmark: NIFTYMIDCAP150_TRI | 2024-01-17..2026-12-24 | EXCHANGE_OFFICIAL_TRI | 5.21% | 5.16% | 9.48% | -20.81% | 17.19% | 0.17 | 0.17 | -0.08 | Rs.548 | Rs.777,753 |

*Note: `75% NIFTY50_TRI + 25% LIQUIDCASE` and `55% NIFTY50_TRI + 20% GOLDBEES + 25% LIQUIDCASE` run official `NIFTY50_TRI` scaled to `NIFTYBEES.NS` share-unit granularity inside `run_backtest` so integer lot sizing, Rs.5,000 gating, +/-5% rules, and Sec 112A taxation match 1:1. Actual Yahoo `NIFTYBEES.NS` (`75/25 ETF Diagnostic`) is also reported directly below it. Note also that the `min=Rs.0` blind fixed-split controls have no Rs 5,000 minimum order, whereas Prism-V2 enforces `>= Rs.5,000` per ticket (`Blind Fixed-Split (min=Rs.5k/bkt, +March Harvest)` is included for a Rs 5,000-bucketed comparison).*

---

## Test 3 - Rolling 3Y & 5Y Cohort Start Dates + 6 Peak Crisis Windows

### 3A. Rolling 3-Year (36-Month) Monthly SIP Cohorts (`N = 154`, starts `2011-04` onward, `[PROXY_HISTORY]`)

| Strategy | Metric | Mean | Median (p50) | 25th Pct (p25) | Worst 10% (p10) | Worst Single |
|---|---|---:|---:|---:|---:|---:|
| Prism-V2 Default LIQUIDCASE | Pre-Tax XIRR | 12.61% | 12.35% | 9.19% | 7.68% | -0.09% |
| Prism-V2 Default LIQUIDCASE | After-Tax XIRR | 11.22% | 10.89% | 8.12% | 7.00% | -0.09% |
| Prism-V2 Default LIQUIDCASE | Max Drawdown | -11.12% | -8.07% | -15.56% | -20.60% | -22.33% |
| Prism-V2 Default LIQUIDCASE | Pre-Tax TWR Sharpe | 0.65 | 0.59 | 0.45 | 0.31 | -0.18 |
| Prism-V2 Default LIQUIDCASE | After-TWR Sharpe | 0.48 | 0.43 | 0.30 | 0.19 | -0.18 |
| Prism-V2 Gilt Split 10% | Pre-Tax XIRR | 12.91% | 12.44% | 9.51% | 7.95% | 0.15% |
| Prism-V2 Gilt Split 10% | After-Tax XIRR | 11.45% | 10.92% | 8.24% | 7.14% | 0.15% |
| Prism-V2 Gilt Split 10% | Max Drawdown | -11.34% | -8.26% | -15.75% | -20.77% | -22.89% |
| Prism-V2 Gilt Split 10% | Pre-Tax TWR Sharpe | 0.67 | 0.61 | 0.49 | 0.30 | -0.11 |
| Prism-V2 Gilt Split 10% | After-TWR Sharpe | 0.50 | 0.45 | 0.31 | 0.18 | -0.11 |
| Blind Fixed-Split (Rs.0, No Harvest) | Pre-Tax XIRR | 12.89% | 12.46% | 9.10% | 7.30% | 0.13% |
| Blind Fixed-Split (Rs.0, No Harvest) | After-Tax XIRR | 11.58% | 11.22% | 8.18% | 6.67% | 0.12% |
| Blind Fixed-Split (Rs.0, No Harvest) | Max Drawdown | -11.25% | -9.32% | -17.32% | -20.12% | -20.61% |
| Blind Fixed-Split (Rs.0, No Harvest) | Pre-Tax TWR Sharpe | 0.65 | 0.59 | 0.44 | 0.32 | -0.26 |
| Blind Fixed-Split (Rs.0, No Harvest) | After-TWR Sharpe | 0.50 | 0.45 | 0.30 | 0.18 | -0.27 |
| Blind Fixed-Split (Rs.0, +Harvest) | Pre-Tax XIRR | 12.72% | 12.30% | 8.94% | 7.34% | 0.17% |
| Blind Fixed-Split (Rs.0, +Harvest) | After-Tax XIRR | 11.30% | 10.95% | 7.94% | 6.63% | 0.17% |
| Blind Fixed-Split (Rs.0, +Harvest) | Max Drawdown | -11.30% | -9.32% | -17.37% | -20.12% | -20.61% |
| Blind Fixed-Split (Rs.0, +Harvest) | Pre-Tax TWR Sharpe | 0.64 | 0.58 | 0.44 | 0.31 | -0.26 |
| Blind Fixed-Split (Rs.0, +Harvest) | After-TWR Sharpe | 0.47 | 0.43 | 0.29 | 0.16 | -0.26 |
| 75% NIFTY50_TRI + 25% LIQ | Pre-Tax XIRR | 11.54% | 11.52% | 8.92% | 4.54% | -8.18% |
| 75% NIFTY50_TRI + 25% LIQ | After-Tax XIRR | 10.69% | 10.70% | 8.03% | 4.10% | -8.18% |
| 75% NIFTY50_TRI + 25% LIQ | Max Drawdown | -16.52% | -12.84% | -15.91% | -29.43% | -32.50% |
| 75% NIFTY50_TRI + 25% LIQ | Pre-Tax TWR Sharpe | 0.44 | 0.42 | 0.26 | 0.12 | -0.43 |
| 75% NIFTY50_TRI + 25% LIQ | After-TWR Sharpe | 0.36 | 0.36 | 0.19 | 0.03 | -0.43 |
| Benchmark: NIFTY50_TRI | Pre-Tax XIRR | 13.39% | 13.60% | 9.63% | 4.31% | -13.10% |
| Benchmark: NIFTY50_TRI | After-Tax XIRR | 12.71% | 13.13% | 9.42% | 4.25% | -13.10% |
| Benchmark: NIFTY50_TRI | Max Drawdown | -21.99% | -16.77% | -21.64% | -38.40% | -39.38% |
| Benchmark: NIFTY50_TRI | Pre-Tax TWR Sharpe | 0.44 | 0.41 | 0.25 | 0.08 | -0.42 |
| Benchmark: NIFTY50_TRI | After-TWR Sharpe | 0.40 | 0.38 | 0.22 | 0.08 | -0.42 |

**3-Year (36-Month) Win Rates (`Default LIQUIDCASE` vs Benchmarks & Blind Controls):**
- vs `NIFTY50_TRI` - After-Tax XIRR: `31.8%` | Max DD shallower: `96.1%` | Pre-Tax Sharpe: `74.7%` | After-TWR Sharpe: `59.7%`
- vs `75% NIFTY50_TRI + 25% LIQ` - After-Tax XIRR: `45.5%` | Max DD shallower: `91.6%` | Pre-Tax Sharpe: `75.3%` | After-TWR Sharpe: `63.6%`
- vs `Blind Fixed-Split (Rs.0, No Harv)` - After-Tax XIRR: `40.3%` | Max DD shallower: `51.9%` | Pre-Tax Sharpe: `54.5%` | After-TWR Sharpe: `48.1%`
- vs `Blind Fixed-Split (Rs.0, +Harv)` - After-Tax XIRR: `55.8%` | Max DD shallower: `55.2%` | Pre-Tax Sharpe: `57.8%` | After-TWR Sharpe: `55.8%`

### 3A. Rolling 5-Year (60-Month) Monthly SIP Cohorts (`N = 130`, starts `2011-04` onward, `[PROXY_HISTORY]`)

| Strategy | Metric | Mean | Median (p50) | 25th Pct (p25) | Worst 10% (p10) | Worst Single |
|---|---|---:|---:|---:|---:|---:|
| Prism-V2 Default LIQUIDCASE | Pre-Tax XIRR | 12.50% | 12.04% | 10.20% | 8.97% | 4.54% |
| Prism-V2 Default LIQUIDCASE | After-Tax XIRR | 11.32% | 10.82% | 9.18% | 8.13% | 4.17% |
| Prism-V2 Default LIQUIDCASE | Max Drawdown | -14.30% | -16.37% | -20.46% | -20.64% | -22.33% |
| Prism-V2 Default LIQUIDCASE | Pre-Tax TWR Sharpe | 0.62 | 0.62 | 0.44 | 0.35 | -0.09 |
| Prism-V2 Default LIQUIDCASE | After-TWR Sharpe | 0.48 | 0.47 | 0.33 | 0.24 | -0.13 |
| Prism-V2 Gilt Split 10% | Pre-Tax XIRR | 12.78% | 12.27% | 10.48% | 9.21% | 4.95% |
| Prism-V2 Gilt Split 10% | After-Tax XIRR | 11.54% | 11.11% | 9.44% | 8.27% | 4.47% |
| Prism-V2 Gilt Split 10% | Max Drawdown | -14.50% | -16.45% | -20.66% | -20.82% | -22.89% |
| Prism-V2 Gilt Split 10% | Pre-Tax TWR Sharpe | 0.64 | 0.67 | 0.46 | 0.37 | -0.05 |
| Prism-V2 Gilt Split 10% | After-TWR Sharpe | 0.50 | 0.52 | 0.33 | 0.26 | -0.11 |
| Blind Fixed-Split (Rs.0, No Harvest) | Pre-Tax XIRR | 12.79% | 12.51% | 10.47% | 8.78% | 4.38% |
| Blind Fixed-Split (Rs.0, No Harvest) | After-Tax XIRR | 11.47% | 11.16% | 9.41% | 7.87% | 3.69% |
| Blind Fixed-Split (Rs.0, No Harvest) | Max Drawdown | -14.46% | -17.55% | -20.16% | -20.45% | -20.66% |
| Blind Fixed-Split (Rs.0, No Harvest) | Pre-Tax TWR Sharpe | 0.63 | 0.65 | 0.45 | 0.33 | -0.06 |
| Blind Fixed-Split (Rs.0, No Harvest) | After-TWR Sharpe | 0.48 | 0.50 | 0.33 | 0.22 | -0.14 |
| Blind Fixed-Split (Rs.0, +Harvest) | Pre-Tax XIRR | 12.54% | 12.15% | 10.15% | 8.72% | 4.39% |
| Blind Fixed-Split (Rs.0, +Harvest) | After-Tax XIRR | 11.36% | 10.95% | 9.20% | 7.87% | 4.03% |
| Blind Fixed-Split (Rs.0, +Harvest) | Max Drawdown | -14.50% | -17.69% | -20.16% | -20.46% | -20.67% |
| Blind Fixed-Split (Rs.0, +Harvest) | Pre-Tax TWR Sharpe | 0.60 | 0.62 | 0.41 | 0.31 | -0.06 |
| Blind Fixed-Split (Rs.0, +Harvest) | After-TWR Sharpe | 0.47 | 0.48 | 0.31 | 0.20 | -0.10 |
| 75% NIFTY50_TRI + 25% LIQ | Pre-Tax XIRR | 11.19% | 11.57% | 9.64% | 7.17% | -0.46% |
| 75% NIFTY50_TRI + 25% LIQ | After-Tax XIRR | 10.52% | 10.78% | 9.01% | 6.82% | -0.51% |
| 75% NIFTY50_TRI + 25% LIQ | Max Drawdown | -21.30% | -15.26% | -29.14% | -29.47% | -32.50% |
| 75% NIFTY50_TRI + 25% LIQ | Pre-Tax TWR Sharpe | 0.40 | 0.41 | 0.27 | 0.12 | -0.33 |
| 75% NIFTY50_TRI + 25% LIQ | After-TWR Sharpe | 0.34 | 0.36 | 0.22 | 0.06 | -0.33 |
| Benchmark: NIFTY50_TRI | Pre-Tax XIRR | 13.03% | 13.34% | 10.90% | 7.68% | -2.94% |
| Benchmark: NIFTY50_TRI | After-Tax XIRR | 11.92% | 12.14% | 10.04% | 7.18% | -2.94% |
| Benchmark: NIFTY50_TRI | Max Drawdown | -28.49% | -21.67% | -38.33% | -38.43% | -39.38% |
| Benchmark: NIFTY50_TRI | Pre-Tax TWR Sharpe | 0.40 | 0.42 | 0.28 | 0.11 | -0.31 |
| Benchmark: NIFTY50_TRI | After-TWR Sharpe | 0.33 | 0.35 | 0.23 | 0.07 | -0.31 |

**5-Year (60-Month) Win Rates (`Default LIQUIDCASE` vs Benchmarks & Blind Controls):**
- vs `NIFTY50_TRI` - After-Tax XIRR: `26.2%` | Max DD shallower: `98.5%` | Pre-Tax Sharpe: `94.6%` | After-TWR Sharpe: `88.5%`
- vs `75% NIFTY50_TRI + 25% LIQ` - After-Tax XIRR: `46.2%` | Max DD shallower: `92.3%` | Pre-Tax Sharpe: `94.6%` | After-TWR Sharpe: `80.8%`
- vs `Blind Fixed-Split (Rs.0, No Harv)` - After-Tax XIRR: `35.4%` | Max DD shallower: `49.2%` | Pre-Tax Sharpe: `46.9%` | After-TWR Sharpe: `56.2%`
- vs `Blind Fixed-Split (Rs.0, +Harv)` - After-Tax XIRR: `55.4%` | Max DD shallower: `55.4%` | Pre-Tax Sharpe: `62.3%` | After-TWR Sharpe: `61.5%`

### 3B. Peak-Funded Crisis Audits (Rs.10,00,000 Seed + Rs.20,000/mo SIP)

#### 2011-2013 Rupee Taper / Chop

| Strategy / Benchmark | Window | Origin | Contributed | Cum Net Ret | Pre XIRR | After XIRR | TWR CAGR | Max DD | Pre Sharpe | After-TWR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Default LIQUIDCASE | 2011-04-01..2013-08-30 | [PROXY_HISTORY] | Rs.1,580,000 | +12.42% | 7.28% | 6.05% | 6.76% | -7.87% | 0.03 | -0.11 | Rs.41,453 | Rs.1,776,239 |
| Gilt Split 10% | 2011-04-01..2013-08-30 | [PROXY_HISTORY] | Rs.1,580,000 | +12.79% | 7.49% | 6.22% | 7.04% | -7.29% | 0.06 | -0.08 | Rs.42,857 | Rs.1,782,049 |
| Blind Split (Rs.0, No Harv) | 2011-04-01..2013-08-30 | [PROXY_HISTORY] | Rs.1,580,000 | +14.74% | 8.57% | 7.13% | 8.26% | -7.43% | 0.20 | 0.04 | Rs.49,401 | Rs.1,812,827 |
| Blind Split (Rs.0, +Harv) | 2011-04-01..2013-08-30 | [PROXY_HISTORY] | Rs.1,580,000 | +15.16% | 8.66% | 7.33% | 8.34% | -7.43% | 0.21 | 0.06 | Rs.45,657 | Rs.1,819,509 |
| Blind Split (Rs.5k, +Harv) | 2011-04-01..2013-08-30 | [PROXY_HISTORY] | Rs.1,580,000 | +15.03% | 8.59% | 7.27% | 8.26% | -7.41% | 0.20 | 0.05 | Rs.45,272 | Rs.1,817,431 |
| 75% N50_TRI + 25% LIQ | 2011-04-01..2013-08-30 | [PROXY_HISTORY] | Rs.1,580,000 | +2.75% | 1.45% | 1.38% | 0.89% | -16.11% | -0.43 | -0.43 | Rs.2,283 | Rs.1,623,388 |
| Old V1 (20%x5) | 2011-04-01..2013-08-30 | [PROXY_HISTORY] | Rs.1,580,000 | +18.59% | 10.06% | 8.90% | 9.78% | -11.22% | 0.26 | 0.17 | Rs.40,476 | Rs.1,873,732 |
| Benchmark: NIFTY50_TRI | 2011-04-01..2013-08-30 | EXCHANGE_OFFICIAL_TRI | Rs.1,580,000 | -2.29% | -1.16% | -1.16% | -1.87% | -22.38% | -0.47 | -0.47 | Rs.0 | Rs.1,543,863 |

#### 2018 IL&FS Liquidity Crisis

| Strategy / Benchmark | Window | Origin | Contributed | Cum Net Ret | Pre XIRR | After XIRR | TWR CAGR | Max DD | Pre Sharpe | After-TWR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Default LIQUIDCASE | 2018-08-31..2018-11-30 | [PROXY_HISTORY] | Rs.1,080,000 | -7.01% | -26.48% | -26.48% | -25.96% | -7.68% | -3.80 | -3.80 | Rs.0 | Rs.1,004,299 |
| Gilt Split 10% | 2018-08-31..2018-11-30 | [PROXY_HISTORY] | Rs.1,080,000 | -7.38% | -27.71% | -27.71% | -27.19% | -8.13% | -3.72 | -3.72 | Rs.0 | Rs.1,000,326 |
| Blind Split (Rs.0, No Harv) | 2018-08-31..2018-11-30 | [PROXY_HISTORY] | Rs.1,080,000 | -7.46% | -27.99% | -27.99% | -27.33% | -7.95% | -4.04 | -4.04 | Rs.0 | Rs.999,407 |
| Blind Split (Rs.0, +Harv) | 2018-08-31..2018-11-30 | [PROXY_HISTORY] | Rs.1,080,000 | -7.46% | -27.99% | -27.99% | -27.33% | -7.95% | -4.04 | -4.04 | Rs.0 | Rs.999,407 |
| Blind Split (Rs.5k, +Harv) | 2018-08-31..2018-11-30 | [PROXY_HISTORY] | Rs.1,080,000 | -7.37% | -27.70% | -27.70% | -27.05% | -7.85% | -4.05 | -4.05 | Rs.0 | Rs.1,000,352 |
| 75% N50_TRI + 25% LIQ | 2018-08-31..2018-11-30 | [PROXY_HISTORY] | Rs.1,080,000 | -4.22% | -16.67% | -16.67% | -16.38% | -9.92% | -1.80 | -1.80 | Rs.0 | Rs.1,034,471 |
| Old V1 (20%x5) | 2018-08-31..2018-11-30 | [PROXY_HISTORY] | Rs.1,080,000 | -10.23% | -36.68% | -36.68% | -35.91% | -10.57% | -3.76 | -3.76 | Rs.0 | Rs.969,497 |
| Benchmark: NIFTY50_TRI | 2018-08-31..2018-11-30 | EXCHANGE_OFFICIAL_TRI | Rs.1,080,000 | -5.95% | -22.87% | -22.87% | -22.77% | -13.34% | -1.71 | -1.71 | Rs.0 | Rs.1,015,731 |

#### 2020 COVID-19 Crash

| Strategy / Benchmark | Window | Origin | Contributed | Cum Net Ret | Pre XIRR | After XIRR | TWR CAGR | Max DD | Pre Sharpe | After-TWR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Default LIQUIDCASE | 2019-12-31..2020-04-30 | [PROXY_HISTORY] | Rs.1,100,000 | -5.76% | -16.96% | -16.96% | -16.92% | -20.47% | -1.15 | -1.15 | Rs.0 | Rs.1,036,689 |
| Gilt Split 10% | 2019-12-31..2020-04-30 | [PROXY_HISTORY] | Rs.1,100,000 | -4.65% | -13.87% | -13.87% | -13.83% | -20.70% | -0.97 | -0.97 | Rs.0 | Rs.1,048,831 |
| Blind Split (Rs.0, No Harv) | 2019-12-31..2020-04-30 | [PROXY_HISTORY] | Rs.1,100,000 | -3.66% | -11.03% | -11.03% | -11.00% | -20.00% | -0.86 | -0.86 | Rs.0 | Rs.1,059,749 |
| Blind Split (Rs.0, +Harv) | 2019-12-31..2020-04-30 | [PROXY_HISTORY] | Rs.1,100,000 | -3.66% | -11.03% | -11.03% | -11.00% | -20.00% | -0.86 | -0.86 | Rs.0 | Rs.1,059,749 |
| Blind Split (Rs.5k, +Harv) | 2019-12-31..2020-04-30 | [PROXY_HISTORY] | Rs.1,100,000 | -3.55% | -10.71% | -10.71% | -10.68% | -19.77% | -0.85 | -0.85 | Rs.0 | Rs.1,060,943 |
| 75% N50_TRI + 25% LIQ | 2019-12-31..2020-04-30 | [PROXY_HISTORY] | Rs.1,100,000 | -13.47% | -36.50% | -36.50% | -36.69% | -28.98% | -1.30 | -1.30 | Rs.0 | Rs.951,787 |
| Old V1 (20%x5) | 2019-12-31..2020-04-30 | [PROXY_HISTORY] | Rs.1,100,000 | -1.06% | -3.29% | -3.29% | -3.47% | -23.57% | -0.37 | -0.37 | Rs.0 | Rs.1,088,332 |
| Benchmark: NIFTY50_TRI | 2019-12-31..2020-04-30 | EXCHANGE_OFFICIAL_TRI | Rs.1,100,000 | -18.20% | -46.78% | -46.78% | -47.19% | -38.32% | -1.13 | -1.13 | Rs.0 | Rs.899,805 |

#### 2022 Fed Hike + Nasdaq -33% + Gilt

| Strategy / Benchmark | Window | Origin | Contributed | Cum Net Ret | Pre XIRR | After XIRR | TWR CAGR | Max DD | Pre Sharpe | After-TWR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Default LIQUIDCASE | 2021-12-31..2022-12-30 | [PROXY_HISTORY] | Rs.1,260,000 | +1.87% | 2.62% | 2.08% | 2.70% | -9.89% | -0.37 | -0.43 | Rs.6,196 | Rs.1,283,592 |
| Gilt Split 10% | 2021-12-31..2022-12-30 | [PROXY_HISTORY] | Rs.1,260,000 | +1.49% | 2.09% | 1.66% | 2.14% | -10.28% | -0.41 | -0.46 | Rs.4,943 | Rs.1,278,821 |
| Blind Split (Rs.0, No Harv) | 2021-12-31..2022-12-30 | [PROXY_HISTORY] | Rs.1,260,000 | +1.60% | 2.25% | 1.78% | 2.24% | -9.86% | -0.43 | -0.48 | Rs.5,308 | Rs.1,280,213 |
| Blind Split (Rs.0, +Harv) | 2021-12-31..2022-12-30 | [PROXY_HISTORY] | Rs.1,260,000 | +1.60% | 2.25% | 1.78% | 2.24% | -9.86% | -0.43 | -0.48 | Rs.5,308 | Rs.1,280,213 |
| Blind Split (Rs.5k, +Harv) | 2021-12-31..2022-12-30 | [PROXY_HISTORY] | Rs.1,260,000 | +1.52% | 2.12% | 1.68% | 2.12% | -9.82% | -0.45 | -0.49 | Rs.5,015 | Rs.1,279,097 |
| 75% N50_TRI + 25% LIQ | 2021-12-31..2022-12-30 | [PROXY_HISTORY] | Rs.1,260,000 | +3.12% | 4.51% | 3.46% | 4.20% | -11.69% | -0.18 | -0.26 | Rs.11,853 | Rs.1,299,277 |
| Old V1 (20%x5) | 2021-12-31..2022-12-30 | [PROXY_HISTORY] | Rs.1,260,000 | +0.91% | 1.27% | 1.00% | 1.07% | -12.95% | -0.41 | -0.43 | Rs.2,998 | Rs.1,271,414 |
| Benchmark: NIFTY50_TRI | 2021-12-31..2022-12-30 | EXCHANGE_OFFICIAL_TRI | Rs.1,260,000 | +3.12% | 4.37% | 3.46% | 3.89% | -15.86% | -0.15 | -0.20 | Rs.10,311 | Rs.1,299,261 |

#### 2021-2024 Omni 3Y Lost Cycle

| Strategy / Benchmark | Window | Origin | Contributed | Cum Net Ret | Pre XIRR | After XIRR | TWR CAGR | Max DD | Pre Sharpe | After-TWR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Default LIQUIDCASE | 2021-10-18..2024-07-03 | [PROXY_HISTORY] | Rs.1,680,000 | +30.82% | 14.64% | 12.95% | 12.49% | -11.02% | 0.74 | 0.53 | Rs.74,658 | Rs.2,197,759 |
| Gilt Split 10% | 2021-10-18..2024-07-03 | [PROXY_HISTORY] | Rs.1,680,000 | +32.72% | 15.29% | 13.69% | 13.40% | -10.28% | 0.84 | 0.65 | Rs.71,344 | Rs.2,229,670 |
| Blind Split (Rs.0, No Harv) | 2021-10-18..2024-07-03 | [PROXY_HISTORY] | Rs.1,680,000 | +29.90% | 14.24% | 12.59% | 12.30% | -10.09% | 0.74 | 0.53 | Rs.72,459 | Rs.2,182,332 |
| Blind Split (Rs.0, +Harv) | 2021-10-18..2024-07-03 | [PROXY_HISTORY] | Rs.1,680,000 | +30.66% | 14.60% | 12.88% | 12.61% | -10.09% | 0.77 | 0.56 | Rs.75,705 | Rs.2,195,010 |
| Blind Split (Rs.5k, +Harv) | 2021-10-18..2024-07-03 | [PROXY_HISTORY] | Rs.1,680,000 | +30.17% | 14.39% | 12.70% | 12.41% | -10.11% | 0.76 | 0.54 | Rs.74,580 | Rs.2,186,796 |
| 75% N50_TRI + 25% LIQ | 2021-10-18..2024-07-03 | [PROXY_HISTORY] | Rs.1,680,000 | +26.07% | 12.22% | 11.10% | 10.59% | -11.89% | 0.38 | 0.27 | Rs.48,163 | Rs.2,117,919 |
| Old V1 (20%x5) | 2021-10-18..2024-07-03 | [PROXY_HISTORY] | Rs.1,680,000 | +38.97% | 17.91% | 16.02% | 15.33% | -13.13% | 0.81 | 0.64 | Rs.87,289 | Rs.2,334,637 |
| Benchmark: NIFTY50_TRI | 2021-10-18..2024-07-03 | EXCHANGE_OFFICIAL_TRI | Rs.1,680,000 | +30.40% | 14.18% | 12.79% | 12.02% | -16.34% | 0.38 | 0.28 | Rs.61,377 | Rs.2,190,778 |

#### 2024-2026 Indian Peak Consolidation

| Strategy / Benchmark | Window | Origin | Contributed | Cum Net Ret | Pre XIRR | After XIRR | TWR CAGR | Max DD | Pre Sharpe | After-TWR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Default LIQUIDCASE | 2024-09-27..2026-12-24 | [PROXY_HISTORY] | Rs.1,560,000 | +14.65% | 8.97% | 7.59% | 9.39% | -16.24% | 0.22 | 0.12 | Rs.43,485 | Rs.1,788,554 |
| Gilt Split 10% | 2024-09-27..2026-12-24 | [PROXY_HISTORY] | Rs.1,560,000 | +14.71% | 9.01% | 7.62% | 9.44% | -15.99% | 0.23 | 0.12 | Rs.43,838 | Rs.1,789,407 |
| Blind Split (Rs.0, No Harv) | 2024-09-27..2026-12-24 | [PROXY_HISTORY] | Rs.1,560,000 | +16.43% | 9.87% | 8.48% | 10.62% | -17.45% | 0.29 | 0.19 | Rs.44,364 | Rs.1,816,346 |
| Blind Split (Rs.0, +Harv) | 2024-09-27..2026-12-24 | [PROXY_HISTORY] | Rs.1,560,000 | +16.43% | 9.87% | 8.48% | 10.62% | -17.45% | 0.29 | 0.19 | Rs.44,364 | Rs.1,816,346 |
| Blind Split (Rs.5k, +Harv) | 2024-09-27..2026-12-24 | [PROXY_HISTORY] | Rs.1,560,000 | +16.25% | 9.76% | 8.39% | 10.50% | -17.34% | 0.29 | 0.19 | Rs.43,505 | Rs.1,813,547 |
| 75% N50_TRI + 25% LIQ | 2024-09-27..2026-12-24 | [PROXY_HISTORY] | Rs.1,560,000 | +2.96% | 2.03% | 1.58% | 1.47% | -11.18% | -0.50 | -0.55 | Rs.13,323 | Rs.1,606,166 |
| Old V1 (20%x5) | 2024-09-27..2026-12-24 | [PROXY_HISTORY] | Rs.1,560,000 | +25.46% | 14.65% | 12.84% | 15.90% | -25.37% | 0.45 | 0.36 | Rs.60,101 | Rs.1,957,177 |
| Benchmark: NIFTY50_TRI | 2024-09-27..2026-12-24 | EXCHANGE_OFFICIAL_TRI | Rs.1,560,000 | +1.51% | 0.89% | 0.81% | 0.07% | -15.10% | -0.48 | -0.48 | Rs.2,229 | Rs.1,583,528 |

---

## Test 4 - SIP Calendar Jitter (`sip_day_of_month_bar` in `{1, 5, 10, 15, 20}`)

### 4A. `2011-2026` `[PROXY_HISTORY]`

| Strategy / Benchmark | Window | Origin | Pre XIRR | After XIRR | TWR CAGR | Max DD | Ann Vol | Pre Sharpe | After-TWR Sharpe | After-XIRR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| SIP Bar  1 (PROXY2011) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.91% | 11.95% | 11.90% | -20.19% | 9.54% | 0.57 | 0.47 | 0.57 | Rs.967,685 | Rs.10,591,543 |
| SIP Bar  5 (PROXY2011) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.91% | 11.95% | 11.90% | -20.14% | 9.51% | 0.57 | 0.47 | 0.57 | Rs.964,462 | Rs.10,576,327 |
| SIP Bar 10 (PROXY2011) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.79% | 11.83% | 11.91% | -20.03% | 9.53% | 0.57 | 0.47 | 0.56 | Rs.942,591 | Rs.10,436,919 |
| SIP Bar 15 (PROXY2011) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.85% | 11.90% | 12.01% | -20.06% | 9.53% | 0.58 | 0.48 | 0.57 | Rs.948,012 | Rs.10,476,238 |
| SIP Bar 20 (PROXY2011) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.83% | 11.87% | 11.71% | -20.12% | 9.58% | 0.54 | 0.44 | 0.56 | Rs.941,387 | Rs.10,410,297 |

- **PROXY2011 Spread (`max - min`):** After-Tax XIRR = `0.12%` | Max DD = `0.17%` | Net Wealth = `Rs.181,246`

### 4B. `2024-2026` `LIVE_ETF`

| Strategy / Benchmark | Window | Origin | Pre XIRR | After XIRR | TWR CAGR | Max DD | Ann Vol | Pre Sharpe | After-TWR Sharpe | After-XIRR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| SIP Bar  1 (LIVE_ETF) | 2024-01-17..2026-12-24 | LIVE_ETF | 10.27% | 8.87% | 13.42% | -15.29% | 11.35% | 0.61 | 0.49 | 0.21 | Rs.16,755 | Rs.821,138 |
| SIP Bar  5 (LIVE_ETF) | 2024-01-17..2026-12-24 | LIVE_ETF | 9.93% | 8.64% | 13.02% | -14.88% | 11.22% | 0.58 | 0.47 | 0.19 | Rs.15,192 | Rs.817,346 |
| SIP Bar 10 (LIVE_ETF) | 2024-01-17..2026-12-24 | LIVE_ETF | 9.74% | 8.50% | 13.30% | -14.31% | 10.95% | 0.62 | 0.51 | 0.18 | Rs.14,444 | Rs.814,241 |
| SIP Bar 15 (LIVE_ETF) | 2024-01-17..2026-12-24 | LIVE_ETF | 10.17% | 8.76% | 13.82% | -14.94% | 11.22% | 0.65 | 0.53 | 0.20 | Rs.16,220 | Rs.815,919 |
| SIP Bar 20 (LIVE_ETF) | 2024-01-17..2026-12-24 | LIVE_ETF | 10.27% | 8.91% | 13.65% | -14.42% | 11.01% | 0.65 | 0.53 | 0.22 | Rs.15,526 | Rs.796,292 |

- **LIVE_ETF Spread (`max - min`):** After-Tax XIRR = `0.41%` | Max DD = `0.98%`

---

## Test 5 - Friction `1x / 2x / 3x` & Diagnostics (`2011-2026 [PROXY_HISTORY]`)

### 5A. Execution Cost & Statutory Fee Multipliers (`1x / 2x / 3x`)

| Strategy & Cost Tier | Pre XIRR | After XIRR | Drop vs 1x | TWR CAGR | Turnover | Total Tax (INR) | Net Wealth (INR) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Default LIQUIDCASE (1x costs) | 12.91% | 11.95% | 0.00%/yr | 11.90% | 6.30x | Rs.967,685 | Rs.10,591,543 |
| Default LIQUIDCASE (2x costs) | 12.83% | 11.87% | 0.08%/yr | 11.77% | 6.24x | Rs.956,554 | Rs.10,516,590 |
| Default LIQUIDCASE (3x costs) | 12.78% | 11.82% | 0.13%/yr | 11.74% | 6.24x | Rs.948,139 | Rs.10,469,677 |
| Gilt Split 10% (1x costs) | 13.02% | 12.04% | 0.00%/yr | 12.14% | 5.92x | Rs.997,950 | Rs.10,675,690 |
| Gilt Split 10% (2x costs) | 12.96% | 11.98% | 0.06%/yr | 12.06% | 5.85x | Rs.989,700 | Rs.10,622,332 |
| Gilt Split 10% (3x costs) | 12.89% | 11.91% | 0.13%/yr | 11.98% | 5.85x | Rs.978,966 | Rs.10,554,652 |

### 5B. Non-Tuning Sensitivity Diagnostics (`band_half_width` & `min_ticket_value`)

| Strategy / Benchmark | Window | Origin | Pre XIRR | After XIRR | TWR CAGR | Max DD | Ann Vol | Pre Sharpe | After-TWR Sharpe | After-XIRR Sharpe | Tax (INR) | Net Wealth |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Diagnostic Band +/-3% (Ticket 5k) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.95% | 11.98% | 11.91% | -20.16% | 9.52% | 0.57 | 0.47 | 0.58 | Rs.972,953 | Rs.10,624,541 |
| Diagnostic Band +/-5% (Ticket 5k) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.91% | 11.95% | 11.90% | -20.19% | 9.54% | 0.57 | 0.47 | 0.57 | Rs.967,685 | Rs.10,591,543 |
| Diagnostic Band +/-8% (Ticket 5k) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.85% | 11.89% | 11.86% | -20.19% | 9.55% | 0.56 | 0.46 | 0.56 | Rs.958,728 | Rs.10,536,879 |
| Diagnostic Min Ticket Rs.5,000 (+/-5%) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.91% | 11.95% | 11.90% | -20.19% | 9.54% | 0.57 | 0.47 | 0.57 | Rs.967,685 | Rs.10,591,543 |
| Diagnostic Min Ticket Rs.7,500 (+/-5%) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.90% | 11.94% | 11.93% | -20.12% | 9.47% | 0.57 | 0.47 | 0.57 | Rs.968,066 | Rs.10,580,668 |
| Diagnostic Min Ticket Rs.10,000 (+/-5%) | 2011-03-29..2026-12-24 | [PROXY_HISTORY] | 12.89% | 11.93% | 11.85% | -20.12% | 9.45% | 0.57 | 0.46 | 0.57 | Rs.968,490 | Rs.10,573,178 |

---

## Test 6 - Circular Block-Bootstrap Monte Carlo (`10,000` paths, `63`-day blocks, seed `42`)

| Strategy | Horizon | Hist Full Max DD | Median Max DD | Worst 5% Max DD | Worst 1% Max DD | P(DD < -20%) | P(DD < -25%) | P(DD < -30%) | P(DD < -35%) | Share > -25% |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Default LIQUIDCASE | 3Y (756d) | -20.19% | -11.16% | -21.36% | -26.05% | 14.25% | 1.44% | 0.19% | 0.02% | 98.56% |
| Default LIQUIDCASE | 5Y (1260d) | -20.19% | -13.15% | -23.30% | -27.90% | 24.07% | 2.77% | 0.44% | 0.05% | 97.23% |
| Default LIQUIDCASE | 15Y (3780d) | -20.19% | -20.19% | -26.93% | -31.32% | 56.95% | 9.49% | 1.75% | 0.24% | 90.51% |
| Gilt Split 10% | 3Y (756d) | -20.35% | -11.36% | -21.52% | -26.30% | 14.87% | 1.61% | 0.20% | 0.03% | 98.39% |
| Gilt Split 10% | 5Y (1260d) | -20.35% | -13.42% | -23.41% | -27.94% | 24.69% | 2.97% | 0.46% | 0.05% | 97.03% |
| Gilt Split 10% | 15Y (3780d) | -20.35% | -20.35% | -27.17% | -31.67% | 58.04% | 9.95% | 1.84% | 0.32% | 90.05% |
| Blind Split (Rs.0, No Harv) | 3Y (756d) | -22.05% | -11.54% | -23.11% | -28.37% | 15.88% | 2.62% | 0.48% | 0.08% | 97.38% |
| Blind Split (Rs.0, No Harv) | 5Y (1260d) | -22.05% | -14.61% | -25.12% | -30.15% | 26.54% | 5.16% | 1.11% | 0.18% | 94.84% |
| Blind Split (Rs.0, No Harv) | 15Y (3780d) | -22.05% | -22.05% | -29.30% | -34.16% | 61.56% | 16.42% | 3.91% | 0.73% | 83.58% |
| Blind Split (Rs.0, +Harv) | 3Y (756d) | -22.02% | -11.63% | -23.24% | -28.43% | 15.99% | 2.69% | 0.50% | 0.08% | 97.31% |
| Blind Split (Rs.0, +Harv) | 5Y (1260d) | -22.02% | -14.74% | -25.19% | -30.44% | 26.77% | 5.36% | 1.18% | 0.18% | 94.64% |
| Blind Split (Rs.0, +Harv) | 15Y (3780d) | -22.02% | -22.02% | -29.37% | -34.31% | 62.02% | 16.93% | 4.08% | 0.76% | 83.07% |
| 75% NIFTY50_TRI + 25% LIQ | 3Y (756d) | -27.32% | -14.33% | -30.67% | -37.77% | 24.40% | 16.43% | 5.98% | 1.86% | 83.57% |
| 75% NIFTY50_TRI + 25% LIQ | 5Y (1260d) | -27.32% | -17.64% | -33.79% | -42.29% | 39.80% | 27.31% | 10.93% | 4.01% | 72.69% |
| 75% NIFTY50_TRI + 25% LIQ | 15Y (3780d) | -27.32% | -27.32% | -40.97% | -48.35% | 79.57% | 63.06% | 32.99% | 14.24% | 36.94% |
| Benchmark: NIFTY50_TRI | 3Y (756d) | -38.28% | -18.32% | -41.84% | -50.84% | 41.57% | 25.67% | 19.11% | 15.20% | 74.33% |
| Benchmark: NIFTY50_TRI | 5Y (1260d) | -38.28% | -22.52% | -46.01% | -55.70% | 61.36% | 41.17% | 31.34% | 25.72% | 58.83% |
| Benchmark: NIFTY50_TRI | 15Y (3780d) | -38.28% | -38.25% | -54.99% | -63.56% | 95.42% | 81.47% | 69.65% | 60.86% | 18.53% |
