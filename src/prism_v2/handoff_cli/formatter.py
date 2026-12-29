"""Verification banner and manual CNC ticket rendering for handoff-cli."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path

from prism_v2.handoff_cli.context import (
    DepositResult,
    HarvestResult,
    ImportLotsResult,
    RecordFillResult,
    StatusResult,
    TicketResult,
    format_safe_error,
    resolve_db_path,
)
from prism_v2.market_data.contracts import INavSnapshot, INavSource, QuoteSnapshot, QuoteSource


def format_verification_banner(
    quotes: Mapping[str, QuoteSnapshot],
    symbols: Sequence[str],
    *,
    mon100_inav: INavSnapshot | None = None,
    show_inav: bool = False,
    connect_diagnostic: str | None = None,
) -> str:
    """Render mandatory per-symbol QuoteSnapshot.source, depth, and MON100 iNAV banner."""
    lines: list[str] = [
        "=" * 92,
        "  PRISM-V2 QUOTE VERIFICATION BANNER",
        "-" * 92,
        f"  {'Symbol':<15} | {'LTP (₹)':>10} | {'Source':<21} | {'Time (IST)':<19} | "
        f"{'Spread':>7} | {'Top5 Ask (₹)':>12}",
        "-" * 92,
    ]
    all_live = bool(symbols)
    for sym in symbols:
        snap = quotes.get(sym)
        if snap is None:
            all_live = False
            lines.append(
                f"  {sym:<15} | {'N/A':>10} | {'MISSING':<21} | {'N/A':<19} | "
                f"{'N/A':>7} | {'N/A':>12}"
            )
            continue
        if snap.source != QuoteSource.ANGEL_ONE_LIVE or snap.ltp is None:
            all_live = False
        ltp_str = f"{snap.ltp:,.2f}" if snap.ltp is not None else "N/A"
        ts_str = snap.timestamp_ist.strftime("%Y-%m-%d %H:%M:%S")
        spread_str = (
            f"{snap.depth.spread_pct * 100.0:.2f}%"
            if snap.depth is not None and snap.depth.spread_pct is not None
            else "N/A"
        )
        ask_str = (
            f"{snap.depth.top5_ask_notional:,.0f}" if snap.depth is not None else "N/A"
        )
        lines.append(
            f"  {sym:<15} | {ltp_str:>10} | {snap.source.value:<21} | "
            f"{ts_str:<19} | {spread_str:>7} | {ask_str:>12}"
        )

    if show_inav:
        lines.append("-" * 92)
        mon_snap = quotes.get("MON100.NS")
        if (
            mon100_inav is None
            or mon100_inav.source == INavSource.UNAVAILABLE
            or mon100_inav.inav is None
        ):
            err = mon100_inav.error if mon100_inav and mon100_inav.error else "unavailable"
            lines.append(f"  MON100 iNAV: UNAVAILABLE ({err}; Cap: +2.50%)")
        else:
            prem_text = "N/A"
            if mon_snap is not None and mon_snap.ltp is not None:
                prem = (mon_snap.ltp - mon100_inav.inav) / mon100_inav.inav
                prem_text = f"{prem:+.2%}"
            lines.append(
                f"  MON100 iNAV: ₹{mon100_inav.inav:,.2f} | Source: {mon100_inav.source.value} | "
                f"Premium: {prem_text} (Cap: +2.50%)"
            )

    lines.append("-" * 92)
    if all_live:
        lines.append("  [VERIFIED LIVE: ALL SYMBOLS ANGEL_ONE_LIVE]")
    else:
        lines.append("  [BLOCKED: UNVERIFIED / STALE QUOTES DETECTED]")
        if connect_diagnostic:
            lines.append(f"  [DIAGNOSTIC] {connect_diagnostic}")
    lines.append("=" * 92)
    return "\n".join(lines)


def _format_db_cli_flag(db_path: Path | str | None) -> str:
    if db_path is None:
        return ""
    raw = str(db_path).strip()
    if not raw or raw == ":memory:":
        return ""
    try:
        default_raw = str(resolve_db_path(None))
        is_default = Path(raw).resolve() == Path(default_raw).resolve()
    except OSError:
        return f' --db "{raw}"'
    return "" if is_default else f' --db "{raw}"'


def format_pending_harvest_reminders(
    pending: Sequence[Mapping[str, object]],
    *,
    db_path: Path | str | None = None,
) -> str:
    """Format prominent reminders for open Day T+1 REBUY harvest legs."""
    if not pending:
        return ""
    db_flag = _format_db_cli_flag(db_path)
    lines = [
        "!" * 92,
        "  [ACTION REQUIRED: OPEN SOLD_AWAITING_REBUY HARVEST T+1 REBUY LEGS]",
        "-" * 92,
    ]
    for row in pending:
        lines.append(
            f"  Plan #{row['id']} | {row['symbol']} | REBUY {row['shares']} sh @ ~₹"
            f"{float(str(row['limit_price'])):,.2f} on {row['rebuy_date']} "
            f"(Status: {row['status']})"
        )
        lines.append(
            f"    Confirm with: prism record-fill --side BUY --symbol {row['symbol']} "
            f"--shares {row['shares']} --price <FILL_PX> --harvest-plan-id {row['id']}"
            f"{db_flag}"
        )
    lines.append("!" * 92)
    return "\n".join(lines)


def format_deposit_report(result: DepositResult) -> str:
    """Render concise cash deposit confirmation."""
    return (
        f"[OK] Recorded DEPOSIT tx #{result.tx_id} on {result.tx_date.isoformat()}: "
        f"+₹{result.amount:,.2f} | Ledger Cash Balance: ₹{result.cash_balance_after:,.2f}"
    )


def format_import_lots_report(result: ImportLotsResult) -> str:
    """Render concise Demat CSV import summary."""
    lines = [
        f"[OK] Imported {result.imported_count} Demat lot(s) as of "
        f"{result.as_of_date.isoformat()} | Cash Balance Unchanged: ₹{result.cash_balance:,.2f}",
    ]
    for sym, sh in result.holdings.items():
        lines.append(f"  - {sym:<15}: {sh} shares")
    return "\n".join(lines)


def format_record_fill_report(result: RecordFillResult) -> str:
    """Render execution fill confirmation and optional realized LTCG/STCG summary."""
    lines = [
        f"[OK] Recorded {result.side} tx #{result.tx_id}: {result.shares} x {result.symbol} "
        f"@ ₹{result.fill_price:,.2f} (Statutory: ₹{result.statutory_cost:,.2f}) | "
        f"Cash Balance: ₹{result.cash_balance_after:,.2f}"
    ]
    for gain in result.realized_gains:
        term = "LTCG" if gain.is_long_term else "STCG"
        lines.append(
            f"  Lot #{gain.lot_id} ({gain.financial_year}, {term}): "
            f"{gain.shares_sold} sh | Net Gain: ₹{gain.gross_gain:+,.2f}"
        )
    if result.harvest_plan_id is not None:
        lines.append(
            f"  Harvest Plan #{result.harvest_plan_id} transitioned -> {result.harvest_status}"
        )
    for warn in result.warnings:
        lines.append(f"  [WARN] {warn}")
    return "\n".join(lines)


def format_status_report(result: StatusResult) -> str:
    """Render portfolio holdings, LTCG/STCG split, weight/drift, harvests, and FY tax."""
    lines: list[str] = []
    if result.pending_harvest_rebuys:
        lines.append(
            format_pending_harvest_reminders(
                result.pending_harvest_rebuys, db_path=result.db_path
            )
        )
    if result.verification_banner:
        lines.append(result.verification_banner)
    lines.extend(
        [
            "=" * 112,
            f"  PRISM-V2 PORTFOLIO STATUS (As Of {result.as_of_date.isoformat()} | "
            f"FY: {result.fy_summary.financial_year})",
            f"  Ledger Cash Balance: ₹{result.cash_balance:,.2f} | "
            f"Sec 112A LTCG Headroom Remaining: ₹{result.sec112a_headroom_remaining:,.2f}",
            "-" * 112,
            f"  {'Symbol':<15} | {'Sh':>6} | {'LTCG':>6} | {'STCG':>6} | "
            f"{'AvgCost':>9} | {'Quote (₹ / Source)':<26} | {'Weight %':>8} | "
            f"{'Target %':>8} | {'Drift':>7}",
            "-" * 112,
        ]
    )
    all_syms = sorted(set(result.target_weights) | set(result.holdings))
    for sym in all_syms:
        sh = result.holdings.get(sym, 0)
        lt = result.ltcg_shares_by_symbol.get(sym, 0)
        st = result.stcg_shares_by_symbol.get(sym, 0)
        basis = result.cost_basis_by_symbol.get(sym, 0.0)
        avg_cost = (basis / sh) if sh > 0 else 0.0
        snap = result.quotes.get(sym)
        if snap is not None and snap.ltp is not None:
            src_lbl = (
                "ANGEL_ONE_LIVE"
                if snap.source == QuoteSource.ANGEL_ONE_LIVE
                else snap.source.value
            )
            ltp_str = f"{snap.ltp:,.2f} ({src_lbl})"
        elif snap is not None:
            ltp_str = f"N/A ({snap.source.value})"
        else:
            ltp_str = "OFFLINE"
        tgt_pct = result.target_weights.get(sym, 0.0) * 100.0
        if sym in result.current_weights:
            wt_str = f"{result.current_weights[sym] * 100.0:>7.1f}%"
            dr_str = f"{result.drift_by_symbol.get(sym, 0.0) * 100.0:>+6.1f}%"
        else:
            wt_str = "     N/A"
            dr_str = "    N/A"
        lines.append(
            f"  {sym:<15} | {sh:>6} | {lt:>6} | {st:>6} | {avg_cost:>9,.2f} | "
            f"{ltp_str:<26} | {wt_str:>8} | {tgt_pct:>7.1f}% | {dr_str:>7}"
        )
    lines.extend(
        [
            "-" * 112,
            f"  Realized {result.fy_summary.financial_year}: "
            f"Eq 112A LTCG ₹{result.fy_summary.raw_eq_112a_ltcg:,.2f} | "
            f"Eq STCG ₹{result.fy_summary.raw_eq_112a_stcg:,.2f} | "
            f"Other LTCG ₹{result.fy_summary.raw_other_ltcg:,.2f} | "
            f"Slab ₹{result.fy_summary.raw_slab_gains:,.2f} | "
            f"Est Tax ₹{result.fy_summary.total_tax:,.2f}",
            "=" * 112,
        ]
    )
    return "\n".join(lines)


def format_ticket_report(result: TicketResult) -> str:
    """Render verification banner + manual CNC LIMIT buy/trim tickets."""
    lines: list[str] = [result.verification_banner]
    if result.mon100_blocked:
        mon_guard = result.plan.guards.get("MON100.NS")
        reason = mon_guard.detail if mon_guard is not None else "MON100 guard blocked"
        lines.append(f"  [BLOCKED: MON100] {reason} -> routing funds to other sleeves")

    lines.extend(
        [
            f"  PRISM-V2 MANUAL CNC LIMIT TICKETS ({result.plan.as_of_date.isoformat()})",
            f"  NAV Before: ₹{result.plan.total_nav_before:,.2f} | "
            f"Settled Cash: ₹{result.plan.cash_before:,.2f} | "
            f"New Deposit: ₹{result.plan.deposit_amount:,.2f}",
            "-" * 92,
        ]
    )
    if result.plan.trim_tickets:
        lines.append("  PROPOSED LTCG-ONLY TRIM TICKETS (MANUAL CNC LIMIT SELL):")
        for t in result.plan.trim_tickets:
            lines.append(
                f"    SELL {t.shares:>5} x {t.symbol:<15} | LIMIT ₹{t.limit_price:>8,.2f} | "
                f"Notional ₹{t.trade_notional:>10,.2f} | Est LTCG ₹{t.expected_ltcg:>9,.2f}"
            )
        lines.append("-" * 92)

    if result.plan.buy_tickets:
        lines.append("  PROPOSED BUY TICKETS (MANUAL CNC LIMIT BUY >= ₹5,000):")
        for t in result.plan.buy_tickets:
            lines.append(
                f"    BUY  {t.shares:>5} x {t.symbol:<15} | LIMIT ₹{t.limit_price:>8,.2f} | "
                f"Notional ₹{t.trade_notional:>10,.2f} | Stat ₹{t.estimated_statutory_cost:>6,.2f}"
            )
    else:
        lines.append("  (No BUY tickets emitted; deployable cash rolled forward cleanly)")

    lines.extend(
        [
            "-" * 92,
            f"  Cash Roll-Forward After Buys: ₹{result.plan.expected_cash_after:,.2f} | "
            f"Pending T+1 Trim Settlement: ₹{result.plan.pending_settlement_cash:,.2f}",
        ]
    )
    for warn in result.plan.warnings:
        lines.append(f"  [NOTE] {warn}")
    lines.append("=" * 92)
    return "\n".join(lines)


def format_harvest_report(result: HarvestResult) -> str:
    """Render pending harvest reminders, verification banner, and T+1 Sec 112A harvest plan."""
    lines: list[str] = []
    if result.pending_harvest_rebuys:
        lines.append(
            format_pending_harvest_reminders(
                result.pending_harvest_rebuys, db_path=result.db_path
            )
        )
    lines.append(result.verification_banner)
    lines.extend(
        [
            f"  MARCH SECTION 112A T+1 HARVEST PLAN ({result.plan.financial_year} | "
            f"Trigger: {result.plan.trigger_date.isoformat()} -> "
            f"Rebuy: {result.plan.rebuy_date.isoformat()})",
            f"  Expected LTCG Harvested: ₹{result.plan.expected_ltcg_harvested:,.2f} | "
            f"Headroom Remaining: ₹{result.plan.headroom_remaining:,.2f}",
            "-" * 92,
        ]
    )
    if result.plan.legs:
        for leg in result.plan.legs:
            lines.append(
                f"    {leg.action:<5} on {leg.scheduled_date.isoformat()} | "
                f"{leg.shares:>5} x {leg.symbol:<15} | LIMIT ₹{leg.limit_price:>8,.2f} | "
                f"Value ₹{leg.estimated_proceeds_or_cost:>10,.2f} | "
                f"LTCG ₹{leg.estimated_ltcg:>9,.2f}"
            )
    else:
        lines.append("  (No eligible Sec 112A harvest legs above minimum gates)")
    if result.saved_plan_ids:
        ids_str = ", ".join(f"#{pid}" for pid in result.saved_plan_ids)
        lines.append(f"  [SAVED] Persisted harvest_plans IDs: {ids_str}")
    for warn in result.plan.warnings:
        lines.append(f"  [WARN] {warn}")
    lines.append("=" * 92)
    return "\n".join(lines)


def _to_json_plain(obj: object, *, secrets: Sequence[str] = ()) -> object:
    if isinstance(obj, str):
        return format_safe_error(obj, secrets)
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Path):
        return str(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: _to_json_plain(getattr(obj, f.name), secrets=secrets)
            for f in fields(obj)
        }
    if isinstance(obj, Mapping):
        return {str(k): _to_json_plain(v, secrets=secrets) for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [_to_json_plain(item, secrets=secrets) for item in obj]
    return obj


def format_result_json(result: object, *, secrets: Sequence[str] = ()) -> str:
    """Serialize any handoff_cli result object deterministically to redacted JSON."""
    return json.dumps(_to_json_plain(result, secrets=secrets), indent=2, allow_nan=False)
