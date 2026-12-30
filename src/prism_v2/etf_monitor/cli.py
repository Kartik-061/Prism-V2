"""Argparse CLI runner for Prism-V2 zero-credential NSE ETF monitor."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence
from typing import cast

import httpx

from prism_v2.etf_monitor.client import EtfMonitorClient
from prism_v2.etf_monitor.contracts import (
    MAX_DISCOVER_SYMBOLS,
    EtfCategory,
    MonitorError,
    MonitorFetchError,
    MonitorThresholds,
    MonitorValidationError,
    MonitorVerdict,
)
from prism_v2.etf_monitor.renderer import (
    SortKey,
    append_monitor_csv,
    format_monitor_json,
    format_monitor_table,
    validate_output_path,
    write_monitor_html,
)


def add_monitor_arguments(parser: argparse.ArgumentParser) -> None:
    """Attach zero-credential NSE ETF monitor flags cleanly to any subparser/parser."""
    parser.add_argument(
        "--symbols",
        default=None,
        help="Comma-separated NSE ETF symbols (e.g. MON100,MAFANG,GOLDBEES,LIQUIDCASE)",
    )
    parser.add_argument(
        "--discover-top",
        type=int,
        default=None,
        help=f"Screen NSE /api/etf and verify top N live iNAVs (1..{MAX_DISCOVER_SYMBOLS})",
    )
    parser.add_argument(
        "--category",
        choices=("overseas", "precious_metal", "fixed_income", "indian_equity", "other"),
        default=None,
        help="Filter ETF symbols by category across watchlist, --symbols, or --discover-top",
    )
    parser.add_argument(
        "--sort-by",
        choices=("verdict", "premium", "turnover", "preset"),
        default="verdict",
        help="Display row ordering",
    )
    parser.add_argument("--max-premium-pct", type=float, default=0.025)
    parser.add_argument("--max-discount-pct", type=float, default=0.025)
    parser.add_argument("--max-spread-pct", type=float, default=0.0035)
    parser.add_argument("--order-size", type=float, default=20_000.0)
    parser.add_argument("--min-depth-multiple", type=float, default=2.0)
    parser.add_argument("--min-turnover-cr", type=float, default=5.0)
    parser.add_argument("--max-impact-cost-pct", type=float, default=0.0025)
    parser.add_argument("--delay", type=float, default=0.25, help="Polite delay between calls (s)")
    parser.add_argument("--timeout", type=float, default=8.0, help="HTTP timeout per call (s)")
    parser.add_argument("--log-csv", default=None, help="Append snapshot rows cleanly to CSV")
    parser.add_argument("--html-out", default=None, help="Write standalone XSS-safe HTML snapshot")
    parser.add_argument("--json", action="store_true", help="Emit strict JSON report to stdout")


def build_monitor_parser(*, prog: str = "prism-monitor") -> argparse.ArgumentParser:
    """Construct argparse parser for zero-credential NSE ETF monitor."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Prism-V2 Public NSE ETF Premium, Live iNAV & Liquidity Monitor "
            "(zero broker credentials or SQLite DB required)"
        ),
    )
    add_monitor_arguments(parser)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    http_client: httpx.Client | None = None,
    prog: str = "prism-monitor",
) -> int:
    """Execute public NSE ETF monitor and return POSIX status code (0/1/2)."""
    parser = build_monitor_parser(prog=prog)
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.symbols is not None and args.discover_top is not None:
            raise MonitorValidationError(
                "Pass either --symbols or --discover-top, not both together"
            )
        if not math.isfinite(args.min_turnover_cr) or args.min_turnover_cr < 0.0:
            raise MonitorValidationError("--min-turnover-cr must be finite and >= 0")
        if not math.isfinite(args.timeout) or args.timeout <= 0.0:
            raise MonitorValidationError("--timeout must be finite and > 0")

        csv_target = (
            validate_output_path(args.log_csv, ensure_parent=False)
            if args.log_csv is not None
            else None
        )
        html_target = (
            validate_output_path(args.html_out, ensure_parent=False)
            if args.html_out is not None
            else None
        )

        thresholds = MonitorThresholds(
            max_premium_pct=args.max_premium_pct,
            max_discount_pct=args.max_discount_pct,
            max_spread_pct=args.max_spread_pct,
            order_size_inr=args.order_size,
            min_depth_multiple=args.min_depth_multiple,
            min_turnover_inr=args.min_turnover_cr * 1e7,
            max_impact_cost_pct=args.max_impact_cost_pct,
        )
        client = EtfMonitorClient(
            timeout_seconds=args.timeout,
            request_delay_seconds=args.delay,
            thresholds=thresholds,
            http_client=http_client,
        )

        cat = EtfCategory(args.category.upper()) if args.category is not None else None
        if args.discover_top is not None:
            report = client.discover_and_monitor(top_n=args.discover_top, category=cat)
        elif args.symbols is not None:
            raw_parts = [part.strip() for part in str(args.symbols).split(",") if part.strip()]
            if not raw_parts:
                raise MonitorValidationError("--symbols cannot be empty")
            report = client.monitor_symbols(raw_parts, category=cat)
        else:
            report = client.monitor_watchlist(category=cat)

        sort_by = cast(SortKey, args.sort_by)
        print(
            format_monitor_json(report, sort_by=sort_by)
            if args.json
            else format_monitor_table(report, sort_by=sort_by)
        )

        all_failed = bool(report.snapshots) and all(
            s.verdict == MonitorVerdict.FETCH_FAILED for s in report.snapshots
        )
        if not all_failed:
            if csv_target is not None:
                append_monitor_csv(report, csv_target)
            if html_target is not None:
                write_monitor_html(report, html_target, sort_by=sort_by)
        if all_failed:
            print("ERROR: All requested NSE ETF symbols failed to fetch.", file=sys.stderr)
            return 2
        return 0
    except MonitorFetchError as exc:
        print(f"ERROR: [{exc.code}] {exc}", file=sys.stderr)
        return 2
    except (MonitorError, OSError, ValueError) as exc:
        code = exc.code if isinstance(exc, MonitorError) else "INVALID_ARGUMENT"
        print(f"ERROR: [{code}] {exc}", file=sys.stderr)
        return 1
