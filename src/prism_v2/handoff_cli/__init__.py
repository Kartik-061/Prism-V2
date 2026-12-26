"""Manual execution handoff CLI boundary for Prism-V2."""

from __future__ import annotations

from prism_v2.handoff_cli.cli import build_parser, main
from prism_v2.handoff_cli.context import (
    DEFAULT_LIVE_DB_RELATIVE,
    CliProviders,
    DepositResult,
    HandoffError,
    HarvestResult,
    ImportLotsResult,
    RecordFillResult,
    StatusResult,
    TicketResult,
    format_safe_error,
    resolve_db_path,
)
from prism_v2.handoff_cli.service import (
    run_deposit,
    run_harvest_march,
    run_import_lots,
    run_record_fill,
    run_status,
    run_ticket,
)

__all__ = [
    "DEFAULT_LIVE_DB_RELATIVE",
    "CliProviders",
    "DepositResult",
    "HandoffError",
    "HarvestResult",
    "ImportLotsResult",
    "RecordFillResult",
    "StatusResult",
    "TicketResult",
    "build_parser",
    "format_safe_error",
    "main",
    "resolve_db_path",
    "run_deposit",
    "run_harvest_march",
    "run_import_lots",
    "run_record_fill",
    "run_status",
    "run_ticket",
]
