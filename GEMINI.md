# Project CODEX — Workspace Rules & Institutional Memory (`Prism-V2`)

## Who We Are & Ecosystem Context (Project CODEX)
This project belongs to **Project CODEX**, a quantitative research and personal portfolio engineering ecosystem in India (NSE/MCX/Global ETFs).
You have sibling reference repos under the parent Project CODEX workspace (strictly READ-ONLY unless explicitly told otherwise):
- **Active live/paper benchmark**: `Forge-Terminal` (NSE Nifty Midcap 150 top-30 EOM momentum, 27.08% net backtest CAGR; currently paper-incubating since 2026-10-06).
- **Halted MCX testbed**: `MCX-Terminal` (Crude/NG ORB; aligned B1.1 showed +4.50% CAGR t=0.37; halted 2026-12-26 after 6-loss streak awaiting `v1.0.2` deploy).
- **Predecessor V1**: `Prism-Terminal` (83-line manual 5-ETF SIP calculator + FIFO exit-tax audit).
- **Documented Negative Results (DO NOT RE-INVENT THESE)**:
  1. `Omni-Terminal` (active Top-2 Dual Momentum + 200-SMA/50-EMA switching across 5 ETFs): LOST to passive Equal-Weight (14.51% vs 15.16% CAGR, -39.47% vs -24.83% Max DD, 0.43 vs 0.68 Sharpe). Never add active timing/momentum switching back to Prism.
  2. `Sector-Terminal` (sector 200-SMA anchor rotation): binary 200-SMA destroyed -307 bps/yr vs buy-and-hold (11.68% vs 14.75%) via whipsaws and depended 240 bps on 6.50% cash yield.
  3. `Alpha-Terminal` / `Bullion-Terminal` / `QMOM-Terminal` / `Atlas-Terminal`: retired due to intraday friction eating gross edge, 20.1% weekend gap ruin on futures, missing Opens, survivorship bias, or negative selection alpha.

## Macro, Tax & Regulatory Reality (As of Dec 2026 — Verify Before Assuming)
- **Macro**: Fed Funds at 4.00%-4.25% (hiked Dec 2026); RBI Repo at 6.00% (+50 bps Dec 2026, "calibrated tightening"); India 10Y G-Sec ~7.20%-7.34%; USD/INR ~92.3-93.0.
- **Taxation (India Finance Act / Sec 112A + Sec 50AA + 4% Cess)**:
  - Equity ETFs (`NIFTYBEES`, `JUNIORBEES`): 20% STCG (<12m), 12.5% LTCG (>12m) with aggregate ₹1.25L/FY annual exemption (+4% cess). Zero-sell SIP defers tax, does NOT avoid exit tax.
  - Gold/Silver ETFs (`GOLDBEES`, `SILVERBEES`): Slab STCG (<12m), 12.5% LTCG (>12m) with NO ₹1.25L exemption.
  - Debt/Liquid ETFs (`LIQUIDCASE`, `GILT5YBEES`): Always slab rate regardless of holding period. Growth-NAV (`LIQUIDCASE`) avoids daily dividend tax/fractional clutter vs `LIQUIDBEES`.
  - Overseas FoF/ETF (`MON100`): Non-equity classification; subject to RBI LRS overseas premium spikes vs iNAV.
- **SEBI April 1, 2026 Framework**: Client-side automated orders require static-IP whitelisting, Exchange Algo IDs, <10 OPS, and limit-order collars (Angel One limits 1 static IP per App ID). Manual limit-order tickets bypass this cleanly.

## Non-Negotiable Engineering & Quant Boundaries
1. **Spec before code**: Always invoke `spec-driven-development` -> `constraint-driven-development` -> `test-driven-development` -> `doubt-driven-development` -> `security-and-hardening`.
2. **Never extrapolate stale metrics or synthetic data**: Use T+1 Open / realistic limit fills + statutory costs + slippage. Label any proxy data (e.g., pre-Feb-2022 COMEX+USDINR Silver proxy) explicitly. Compare equity ETFs against Total Return Indices (TRI), never Price Return (`^NSEI`).
3. **Never write secrets or leak logs**: Enforce `.gitignore` on `.env`, `*broker*.json`, `*credentials*`, `*.db`. Suppress `SmartApi` (`logging.getLogger('smartConnect').setLevel(logging.CRITICAL)`) and `logzero` handlers so API keys/PINs/TOTPs never touch log files.
4. **Never repeat Prism-V1 defects**:
   - Never let `pytest` write to production CSVs/DBs (`tmp_path` always required).
   - Never check nonexistent provider attributes (`is_mock`/`is_fallback`) — verify per-quote `source` (`ANGEL_ONE_LIVE` vs `FALLBACK_VERIFIED_DATA`) explicitly on every symbol.
   - Use **Growth-NAV `LIQUIDCASE`** over `LIQUIDBEES`, check bid-ask spreads / secondary depth before sizing any Gilt ETF, and verify `MON100` live price vs AMC iNAV before issuing buy tickets.
5. **No live broker order dispatch without explicit user sign-off**: Default to manual CNC limit buy tickets (`>= ₹5,000` minimum order gate to avoid DP exit fee drag).