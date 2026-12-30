# Capability Map: Prism-V2

**Initiative:** Prism-V2 — Passive Multi-Asset Portfolio Engine, FIFO Tax-Lot Ledger, and Manual CNC Execution Handoff  
**Parent Ecosystem:** Project CODEX  
**Non-Negotiable Architecture:** Strictly passive/structural strategic allocation + threshold cash-flow rebalancing + tax optimization. Zero moving-average switches or momentum timing (`Omni-Terminal` / `Sector-Terminal` negative results). Zero automated broker order dispatch (SEBI April 1, 2026 compliance via manual CNC LIMIT tickets).

## Module Map

| Module id | Responsibility | Depends on |
|---|---|---|
| `market-data` | Canonical 6-sleeve + benchmark + candidate instrument registry (`InstrumentSpec`, `AssetClass`, `TaxCategory`), boundary data types (`QuoteSnapshot`, `MarketDepth`, `INavSnapshot`, `HistoricalSeries`), Angel One SmartAPI read-only quote & `FULL` 5-level depth adapter (`0.35s` pacing, credential-log suppression before import/init, dynamic ScripMaster token verification with `alt_tokens`, strict per-symbol `source == 'ANGEL_ONE_LIVE'` reporting), `MON100` live iNAV fetcher (no synthetic fallback), and Nifty 50 / Nifty Next 50 **TRI** + asset historical pipeline (explicitly tagging `[PROXY_HISTORY]` spans) | — |
| `tax-ledger` | SQLite FIFO lot store (`lots`, `transactions`, `realized_gains`, `cash_ledger`, `harvest_plans`), Indian tax-law engine (exact `relativedelta(years=1)` calendar-anniversary LTCG check; Equity Sec 112A `₹1.25L` FY cap with `--ltcg-used` headroom; Gold/Silver & Overseas ETFs 12.5% LTCG / 31.2% default slab STCG; Debt Sec 50AA always slab + 4% cess), existing Demat lot importer, and mid-March Sec 112A `T+1` Harvest Planner (`Day T` sell ticket -> `Day T+1` rebuy ticket, zero same-day same-ISIN netting) | `market-data` |
| `rebalancer` | Pure deterministic allocation & guard engine shared 1:1 by CLI and backtest: `±5%` absolute weight band cash-flow SIP allocator (`6` default sleeves: Equities 55% [`NIFTYBEES` 25%, `JUNIORBEES` 15%, `MON100` 15%], Precious Metals 20% [`GOLDBEES` 12.5%, `SILVERBEES` 7.5%], Fixed Income 25% [`LIQUIDCASE` 25%]; plus configurable `GILT5YBEES` variant), `>= ₹5,000` per-ETF greedy chunking with residual `cash_balance` carry-forward, `target + 5%` buy-freeze and `target + 10%` strictly-LTCG (`> 12m`) trim check, `MON100` `+2.5%` iNAV premium blocker, and `<= 0.35%` spread / `>= 2x` top-5 ask depth guard | `market-data`, `tax-ledger` |
| `handoff-cli` | Zero-daemon CLI entrypoints (`ticket`, `import-lots`, `record-fill`, `harvest-march`, `status`, plus optional `monitor` forwarding): pulls live quotes/depth/iNAV, enforces per-symbol `source == 'ANGEL_ONE_LIVE'` verification banner (never V1's phantom `is_mock`/`is_fallback` attributes), prints manual CNC LIMIT buy/trim/`T+1` harvest tickets (`>= ₹5,000` gate), and commits confirmed fills atomically to `tax-ledger` | `market-data`, `tax-ledger`, `rebalancer`, `etf-monitor` |
| `backtest-audit` | Isolated historical evaluation engine (`tmp_path`-safe; zero live DB/CSV writes): tests Prism-V2 allocation variants (including `LIQUIDCASE`-only vs `15% LIQUIDCASE + 10% GILT5YBEES`, and `+10%` LTCG trim vs pure cash-flow throttling) across both unproxied post-2022/2024 live-ETF history and 2011–2026 `[PROXY_HISTORY]` against Nifty 50 **TRI** and Nifty Next 50 **TRI** using `T+1 Open`/limit-fill pricing, statutory costs, and full exit-tax liquidation (`rebalancer` + `tax-ledger` called directly for 1:1 parity) | `market-data`, `tax-ledger`, `rebalancer` |
| `etf-monitor` | Zero-credential, zero-ledger public NSE ETF Premium, iNAV & Liquidity Monitor (`prism-monitor`, `python -m prism_v2.etf_monitor`, and `prism monitor`): reads public NSE `NextApi` live `iNAV`, 5-level `orderBook`, `impactCost %`, and daily `₹` turnover + `/api/etf` bounded discovery (`<= 25`), isolates `inav <= 0` as `STALE_T1_NAV_ONLY`, and exports tables, formula-safe CSV logs, JSON, and offline single-file HTML snapshots | `market-data` |

## Build Order

```text
market-data ──┬──► tax-ledger ──► rebalancer ──┬──► handoff-cli
              │                                └──► backtest-audit
              └──────────────────► etf-monitor ───► handoff-cli (`prism monitor`)
```

`market-data` → `tax-ledger` → `rebalancer` → `etf-monitor`, `handoff-cli`, `backtest-audit` (`etf-monitor` shares only `market-data` with zero coupling to `tax-ledger` or broker credentials).

## Interface & Parity Invariants

1. **Single source of truth for instruments & types:** `market-data` owns `InstrumentSpec`, `QuoteSnapshot`, `MarketDepth`, `INavSnapshot`, and `HistoricalBar`. Downstream modules consume those typed contracts rather than redefining `MACRO_ASSETS` or tax category tables.
2. **1:1 Parity Rule:** `backtest-audit` MUST invoke `rebalancer` (chunking, `>= ₹5,000` per-ticket gate, band/cap rules) and `tax-ledger` (FIFO matching, `relativedelta(years=1)` LTCG boundary, statutory tax & cess) directly—never via duplicated simulation loops.
3. **Read-Only Broker Access:** `market-data` uses Angel One SmartAPI exclusively for read-only market data (`ltpData`, `getMarketData("FULL")`, `getCandleData`, `searchScrip`) and respects the single-session / `0.35s` pacing constraint.
