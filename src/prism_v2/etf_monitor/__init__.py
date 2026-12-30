"""Public boundary exports for Prism-V2 zero-credential NSE ETF Monitor."""

from __future__ import annotations

from prism_v2.etf_monitor.analyzer import classify_etf_snapshot
from prism_v2.etf_monitor.cli import build_monitor_parser, main
from prism_v2.etf_monitor.client import (
    EtfMonitorClient,
    parse_nse_order_book,
    parse_nse_symbol_payload,
    screen_nse_etf_candidates,
)
from prism_v2.etf_monitor.contracts import (
    DEFAULT_MONITOR_UNIVERSE,
    MAX_DISCOVER_SYMBOLS,
    VERDICT_PRECEDENCE,
    EtfCategory,
    EtfSnapshot,
    INavStatus,
    MonitorError,
    MonitorFetchError,
    MonitorReport,
    MonitorThresholds,
    MonitorValidationError,
    MonitorVerdict,
    classify_etf_category,
    normalize_nse_etf_symbol,
    sanitize_terminal_text,
)
from prism_v2.etf_monitor.renderer import (
    SortKey,
    append_monitor_csv,
    format_monitor_json,
    format_monitor_table,
    render_monitor_html,
    sort_snapshots,
    validate_output_path,
    write_monitor_html,
)

__all__ = [
    "DEFAULT_MONITOR_UNIVERSE",
    "MAX_DISCOVER_SYMBOLS",
    "VERDICT_PRECEDENCE",
    "EtfCategory",
    "EtfMonitorClient",
    "EtfSnapshot",
    "INavStatus",
    "MonitorError",
    "MonitorFetchError",
    "MonitorReport",
    "MonitorThresholds",
    "MonitorValidationError",
    "MonitorVerdict",
    "SortKey",
    "append_monitor_csv",
    "build_monitor_parser",
    "classify_etf_category",
    "classify_etf_snapshot",
    "format_monitor_json",
    "format_monitor_table",
    "main",
    "normalize_nse_etf_symbol",
    "parse_nse_order_book",
    "parse_nse_symbol_payload",
    "render_monitor_html",
    "sanitize_terminal_text",
    "screen_nse_etf_candidates",
    "sort_snapshots",
    "validate_output_path",
    "write_monitor_html",
]
