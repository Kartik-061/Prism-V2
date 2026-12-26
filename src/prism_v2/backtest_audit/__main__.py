"""Standalone CLI runner enabling `python -m prism_v2.backtest_audit`."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import cast

from prism_v2.backtest_audit.contracts import (
    BacktestError,
    BacktestScenario,
    BacktestValidationError,
    HistoryMode,
)
from prism_v2.backtest_audit.reporting import (
    compare_scenarios,
    format_audit_markdown,
    write_audit_outputs,
)
from prism_v2.market_data.contracts import MarketDataError
from prism_v2.rebalancer.contracts import SleeveVariant


def build_backtest_parser() -> argparse.ArgumentParser:
    """Construct argparse parser for backtest_audit."""
    parser = argparse.ArgumentParser(
        prog="python -m prism_v2.backtest_audit",
        description="Prism-V2 Multi-Asset Backtest & Exit-Tax Audit Runner",
    )
    parser.add_argument(
        "--mode",
        choices=("live_only", "proxy_extended_2011"),
        default="live_only",
    )
    parser.add_argument(
        "--variant",
        choices=("default_liquidcase", "gilt_split_10"),
        default="default_liquidcase",
    )
    parser.add_argument("--seed", type=float, default=0.0)
    parser.add_argument("--deposit", type=float, default=20_000.0)
    parser.add_argument("--start", default=None, help="YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="YYYY-MM-DD")
    parser.add_argument("--disable-trim", action="store_true")
    parser.add_argument("--disable-harvest", action="store_true")
    parser.add_argument("--out-dir", default=None, help="Optional output folder for Markdown/CSV")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run requested backtest audit and output Markdown summary (stdout or --out-dir)."""
    args = build_backtest_parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.out_dir is not None and not str(args.out_dir).strip():
            raise BacktestValidationError("--out-dir cannot be empty or whitespace")
        scenario = BacktestScenario(
            name=f"{args.variant} ({args.mode})",
            history_mode=cast(HistoryMode, args.mode),
            variant=cast(SleeveVariant, args.variant),
            start_date=date.fromisoformat(args.start) if args.start else None,
            end_date=date.fromisoformat(args.end) if args.end else None,
            initial_seed=args.seed,
            monthly_deposit=args.deposit,
            enable_ltcg_trim=not args.disable_trim,
            enable_march_harvest=not args.disable_harvest,
        )
        results = compare_scenarios([scenario])
        md_text = format_audit_markdown(results)
        print(md_text)
        if args.out_dir is not None:
            write_audit_outputs(results, Path(args.out_dir))
        return 0
    except (BacktestError, MarketDataError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
