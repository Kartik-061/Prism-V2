"""Public boundary exports for prism_v2.backtest_audit."""

from __future__ import annotations

from prism_v2.backtest_audit.benchmarks import simulate_tri_benchmark
from prism_v2.backtest_audit.contracts import (
    BacktestDataError,
    BacktestError,
    BacktestResult,
    BacktestScenario,
    BacktestValidationError,
    BenchmarkResult,
    LiquidationAudit,
    StrategyMetrics,
)
from prism_v2.backtest_audit.engine import run_backtest
from prism_v2.backtest_audit.metrics import (
    compute_daily_twr_series,
    compute_strategy_metrics,
    compute_xirr,
)
from prism_v2.backtest_audit.reporting import (
    compare_scenarios,
    format_audit_markdown,
    write_audit_outputs,
)

__all__ = [
    "BacktestDataError",
    "BacktestError",
    "BacktestResult",
    "BacktestScenario",
    "BacktestValidationError",
    "BenchmarkResult",
    "LiquidationAudit",
    "StrategyMetrics",
    "compare_scenarios",
    "compute_daily_twr_series",
    "compute_strategy_metrics",
    "compute_xirr",
    "format_audit_markdown",
    "run_backtest",
    "simulate_tri_benchmark",
    "write_audit_outputs",
]
