"""Argparse CLI entrypoint for Prism-V2 manual execution handoff."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Literal, cast

from prism_v2.etf_monitor.cli import add_monitor_arguments
from prism_v2.etf_monitor.cli import main as etf_monitor_main
from prism_v2.handoff_cli.context import (
    CliProviders,
    HandoffError,
    _default_quote_factory,
    collect_sensitive_values,
    extract_config_file_secrets,
    format_safe_error,
)
from prism_v2.handoff_cli.formatter import (
    format_deposit_report,
    format_harvest_report,
    format_import_lots_report,
    format_record_fill_report,
    format_result_json,
    format_status_report,
    format_ticket_report,
)
from prism_v2.handoff_cli.service import (
    run_deposit,
    run_harvest_march,
    run_import_lots,
    run_record_fill,
    run_status,
    run_ticket,
)
from prism_v2.rebalancer.contracts import SleeveVariant
from prism_v2.tax_ledger.contracts import FillRequest


def _parse_date_opt(raw: str | None) -> date | None:
    if raw is None:
        return None
    return date.fromisoformat(raw)


def _add_broker_config_flags(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--config",
        default=None,
        help="Explicit Angel One JSON config file path",
    )
    subparser.add_argument(
        "--no-sibling-config",
        action="store_true",
        help="Disable sibling Project CODEX credential fallback lookup",
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct Prism-V2 manual handoff CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="prism",
        description="Prism-V2 Passive Multi-Asset Portfolio & Tax Handoff CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_dep = sub.add_parser("deposit", help="Record cash deposit into SQLite ledger")
    p_dep.add_argument("--amount", type=float, required=True)
    p_dep.add_argument("--date", default=None, help="Deposit date (YYYY-MM-DD, default IST today)")
    p_dep.add_argument("--external-ref", default=None)
    p_dep.add_argument("--notes", default="")
    p_dep.add_argument("--db", default=None)
    p_dep.add_argument("--json", action="store_true")

    p_stat = sub.add_parser(
        "status", help="Inspect holdings, lot ages, pending harvests, and FY tax"
    )
    p_stat.add_argument("--db", default=None)
    p_stat.add_argument(
        "--variant",
        choices=("default_liquidcase", "gilt_split_10"),
        default="default_liquidcase",
    )
    p_stat.add_argument("--fy", default=None)
    p_stat.add_argument("--ltcg-used", type=float, default=0.0)
    p_stat.add_argument("--offline", action="store_true")
    _add_broker_config_flags(p_stat)
    p_stat.add_argument("--json", action="store_true")

    p_tkt = sub.add_parser("ticket", help="Generate manual CNC LIMIT buy/trim tickets")
    p_tkt.add_argument("--deposit", type=float, default=20_000.0)
    p_tkt.add_argument("--cash-already-deposited", action="store_true")
    p_tkt.add_argument("--db", default=None)
    p_tkt.add_argument(
        "--variant",
        choices=("default_liquidcase", "gilt_split_10"),
        default="default_liquidcase",
    )
    p_tkt.add_argument("--mon100-inav", type=float, default=None)
    p_tkt.add_argument("--strict-inav", action="store_true")
    p_tkt.add_argument("--allow-missing-depth", action="store_true")
    p_tkt.add_argument("--disable-ltcg-trim", action="store_true")
    _add_broker_config_flags(p_tkt)
    p_tkt.add_argument("--json", action="store_true")

    p_fill = sub.add_parser("record-fill", help="Record confirmed BUY/SELL fill atomically")
    p_fill.add_argument("--side", choices=("BUY", "SELL"), required=True)
    p_fill.add_argument("--symbol", required=True)
    p_fill.add_argument("--shares", type=int, required=True)
    p_fill.add_argument("--price", type=float, required=True)
    p_fill.add_argument("--date", default=None)
    p_fill.add_argument("--statutory-cost", type=float, default=0.0)
    p_fill.add_argument("--deposit", type=float, default=0.0)
    p_fill.add_argument("--external-ref", default=None)
    p_fill.add_argument("--harvest-plan-id", type=int, default=None)
    p_fill.add_argument("--notes", default="")
    p_fill.add_argument("--allow-negative-cash", action="store_true")
    p_fill.add_argument("--db", default=None)
    p_fill.add_argument("--json", action="store_true")

    p_imp = sub.add_parser("import-lots", help="Import existing Demat lots from CSV")
    p_imp.add_argument(
        "--csv",
        required=True,
        help="CSV path (symbol,acquired_date,shares,unit_cost[,notes])",
    )
    p_imp.add_argument("--as-of", default=None)
    p_imp.add_argument("--external-ref", default=None)
    p_imp.add_argument("--db", default=None)
    p_imp.add_argument("--json", action="store_true")

    p_harv = sub.add_parser(
        "harvest-march", help="Plan March Sec 112A T+1 sell/rebuy harvest tickets"
    )
    p_harv.add_argument("--date", default=None)
    p_harv.add_argument("--next-trading-date", default=None)
    p_harv.add_argument("--ltcg-used", type=float, default=0.0)
    p_harv.add_argument("--min-ticket-value", type=float, default=5_000.0)
    p_harv.add_argument("--min-tax-saved", type=float, default=50.0)
    p_harv.add_argument("--allow-small-harvest", action="store_true")
    p_harv.add_argument("--save", action="store_true")
    p_harv.add_argument("--db", default=None)
    _add_broker_config_flags(p_harv)
    p_harv.add_argument("--json", action="store_true")

    p_mon = sub.add_parser(
        "monitor",
        help="Run zero-credential public NSE ETF premium & liquidity monitor",
    )
    add_monitor_arguments(p_mon)

    return parser


def main(argv: Sequence[str] | None = None, *, providers: CliProviders | None = None) -> int:
    """Execute CLI command and return POSIX exit status code (0/1/2)."""
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    if effective_argv and effective_argv[0] == "monitor":
        return etf_monitor_main(effective_argv[1:])

    parser = build_parser()
    args = parser.parse_args(effective_argv)
    deps = providers or CliProviders()
    base_secrets = list(collect_sensitive_values(deps))
    raw_cfg = getattr(args, "config", None)
    cfg_path = Path(raw_cfg) if isinstance(raw_cfg, str) and raw_cfg.strip() else None
    allow_sibling = not bool(getattr(args, "no_sibling_config", False))
    if (
        args.command in {"status", "ticket", "harvest-march"}
        and not bool(getattr(args, "offline", False))
        and (cfg_path is not None or deps.quote_client_factory is _default_quote_factory)
    ):
        base_secrets.extend(extract_config_file_secrets(cfg_path, allow_sibling))

    try:
        if args.command == "deposit":
            res_dep = run_deposit(
                db_path=args.db,
                tx_date=_parse_date_opt(args.date),
                amount=args.amount,
                external_ref=args.external_ref,
                notes=args.notes,
                providers=deps,
            )
            print(
                format_result_json(res_dep, secrets=base_secrets)
                if args.json
                else format_deposit_report(res_dep)
            )
            return 0

        if args.command == "status":
            res_stat = run_status(
                db_path=args.db,
                variant=cast(SleeveVariant, args.variant),
                financial_year=args.fy,
                external_ltcg_used=args.ltcg_used,
                offline=args.offline,
                config_path=cfg_path,
                allow_sibling_config=allow_sibling,
                providers=deps,
            )
            print(
                format_result_json(res_stat, secrets=base_secrets)
                if args.json
                else format_status_report(res_stat)
            )
            return 0

        if args.command == "ticket":
            res_tkt = run_ticket(
                db_path=args.db,
                deposit_amount=args.deposit,
                cash_already_deposited=args.cash_already_deposited,
                variant=cast(SleeveVariant, args.variant),
                mon100_inav_override=args.mon100_inav,
                strict_inav=args.strict_inav,
                allow_missing_depth=args.allow_missing_depth,
                enable_ltcg_trim=not args.disable_ltcg_trim,
                config_path=cfg_path,
                allow_sibling_config=allow_sibling,
                providers=deps,
            )
            print(
                format_result_json(res_tkt, secrets=base_secrets)
                if args.json
                else format_ticket_report(res_tkt)
            )
            return 0

        if args.command == "record-fill":
            trade_dt = _parse_date_opt(args.date) or deps.today_fn()
            res_fill = run_record_fill(
                db_path=args.db,
                fill=FillRequest(
                    trade_date=trade_dt,
                    symbol=args.symbol,
                    side=cast(Literal["BUY", "SELL"], args.side),
                    shares=args.shares,
                    fill_price=args.price,
                    statutory_cost=args.statutory_cost,
                    external_ref=args.external_ref,
                    notes=args.notes,
                ),
                deposit_amount=args.deposit,
                harvest_plan_id=args.harvest_plan_id,
                allow_negative_cash=args.allow_negative_cash,
                providers=deps,
            )
            print(
                format_result_json(res_fill, secrets=base_secrets)
                if args.json
                else format_record_fill_report(res_fill)
            )
            return 0

        if args.command == "import-lots":
            res_imp = run_import_lots(
                db_path=args.db,
                csv_path=Path(args.csv),
                as_of_date=_parse_date_opt(args.as_of),
                external_ref=args.external_ref,
                providers=deps,
            )
            print(
                format_result_json(res_imp, secrets=base_secrets)
                if args.json
                else format_import_lots_report(res_imp)
            )
            return 0

        if args.command == "harvest-march":
            res_harv = run_harvest_march(
                db_path=args.db,
                as_of_date=_parse_date_opt(args.date),
                next_trading_date=_parse_date_opt(args.next_trading_date),
                external_ltcg_used=args.ltcg_used,
                min_ticket_value=args.min_ticket_value,
                min_tax_saved=args.min_tax_saved,
                allow_small_harvest=args.allow_small_harvest,
                save=args.save,
                config_path=cfg_path,
                allow_sibling_config=allow_sibling,
                providers=deps,
            )
            print(
                format_result_json(res_harv, secrets=base_secrets)
                if args.json
                else format_harvest_report(res_harv)
            )
            return 0

    except HandoffError as exc:
        if exc.banner:
            print(exc.banner, file=sys.stderr)
        print(f"ERROR: [{exc.code}] {exc.message}", file=sys.stderr)
        return exc.exit_code
    except ValueError as exc:
        safe_msg = format_safe_error(exc, base_secrets)
        print(f"ERROR: [INVALID_ARGUMENT] {safe_msg}", file=sys.stderr)
        return 1

    return 1
