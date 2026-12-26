"""A/B comparison runner and Markdown/CSV audit formatters for backtest_audit."""

from __future__ import annotations

import csv
from collections.abc import Mapping, Sequence
from pathlib import Path

from prism_v2.backtest_audit.contracts import (
    BacktestResult,
    BacktestScenario,
    BacktestValidationError,
)
from prism_v2.backtest_audit.engine import run_backtest
from prism_v2.market_data.contracts import HistoricalSeries
from prism_v2.market_data.tri_history import HistoricalDataStore


def compare_scenarios(
    scenarios: Sequence[BacktestScenario],
    *,
    universe_history: Mapping[str, HistoricalSeries] | None = None,
    store: HistoricalDataStore | None = None,
) -> list[BacktestResult]:
    """Execute one or more BacktestScenarios cleanly with shared store/history."""
    hist_store = store or (HistoricalDataStore() if universe_history is None else None)
    return [
        run_backtest(scen, universe_history=universe_history, store=hist_store)
        for scen in scenarios
    ]


def format_audit_markdown(results: Sequence[BacktestResult]) -> str:
    """Format A/B comparison table including TRI benchmarks and [PROXY_HISTORY] tags."""
    if not results:
        return "# Prism-V2 Backtest Audit\n\n*(No scenarios executed.)*\n"

    lines = [
        "# Prism-V2 Multi-Asset Empirical Backtest & Exit-Tax Audit",
        "",
        "| Strategy / Benchmark | Window | Origin Tag | Pre-Tax XIRR | After-Tax XIRR | "
        "TWR CAGR | Max DD | Sharpe | Total Tax (₹) | Net Wealth (₹) |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    seen_benchmarks: set[str] = set()
    for res in results:
        tag = "[PROXY_HISTORY]" if res.has_proxy_history else "LIVE_ETF"
        window = f"{res.start_date.isoformat()}..{res.end_date.isoformat()}"
        lines.append(
            f"| **{res.scenario.name}** | {window} | {tag} | "
            f"{res.metrics.pre_tax_xirr * 100.0:.2f}% | "
            f"{res.metrics.after_tax_xirr * 100.0:.2f}% | "
            f"{res.metrics.twr_cagr * 100.0:.2f}% | "
            f"{res.metrics.max_drawdown * 100.0:.2f}% | "
            f"{res.metrics.sharpe_ratio:.2f} | "
            f"₹{res.liquidation.total_lifetime_tax:,.0f} | "
            f"₹{res.liquidation.net_after_tax_wealth:,.0f} |"
        )
        for b_sym, b_res in res.benchmarks.items():
            key = (
                f"{b_sym}:{window}:{res.scenario.initial_seed}:{res.scenario.monthly_deposit}:"
                f"{res.scenario.sip_day_of_month_bar}:{res.scenario.external_ltcg_used}:"
                f"{res.scenario.tax_policy!r}"
            )
            if key in seen_benchmarks:
                continue
            seen_benchmarks.add(key)
            lines.append(
                f"| Benchmark: {b_sym} | {window} | {b_res.origin.value} | "
                f"{b_res.metrics.pre_tax_xirr * 100.0:.2f}% | "
                f"{b_res.metrics.after_tax_xirr * 100.0:.2f}% | "
                f"{b_res.metrics.twr_cagr * 100.0:.2f}% | "
                f"{b_res.metrics.max_drawdown * 100.0:.2f}% | "
                f"{b_res.metrics.sharpe_ratio:.2f} | "
                f"₹{b_res.liquidation.total_lifetime_tax:,.0f} | "
                f"₹{b_res.liquidation.net_after_tax_wealth:,.0f} |"
            )

    proxy_notes = [lbl for res in results for lbl in res.proxy_labels]
    if proxy_notes:
        lines.extend(["", "## Proxy History Disclosures", ""])
        for note in dict.fromkeys(proxy_notes):
            lines.append(f"- {note}")

    return "\n".join(lines) + "\n"


def _csv_safe_cell(text: str) -> str:
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


def write_audit_outputs(results: Sequence[BacktestResult], out_dir: Path) -> tuple[Path, Path]:
    """Write Markdown summary and CSV metrics explicitly into caller-supplied out_dir."""
    if out_dir.is_symlink():
        raise BacktestValidationError(f"Refusing symlink out_dir: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "audit_summary.md"
    csv_path = out_dir / "audit_metrics.csv"
    if md_path.is_symlink() or csv_path.is_symlink():
        raise BacktestValidationError("Refusing to overwrite symlink audit output file")
    md_path.write_text(format_audit_markdown(results), encoding="utf-8")

    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "name",
                "origin_tag",
                "start_date",
                "end_date",
                "pre_tax_xirr",
                "after_tax_xirr",
                "twr_cagr",
                "max_drawdown",
                "sharpe_ratio",
                "total_lifetime_tax",
                "net_after_tax_wealth",
            ]
        )
        for res in results:
            writer.writerow(
                [
                    _csv_safe_cell(res.scenario.name),
                    "PROXY_HISTORY" if res.has_proxy_history else "LIVE_ETF",
                    res.start_date.isoformat(),
                    res.end_date.isoformat(),
                    f"{res.metrics.pre_tax_xirr:.6f}",
                    f"{res.metrics.after_tax_xirr:.6f}",
                    f"{res.metrics.twr_cagr:.6f}",
                    f"{res.metrics.max_drawdown:.6f}",
                    f"{res.metrics.sharpe_ratio:.4f}",
                    f"{res.liquidation.total_lifetime_tax:.2f}",
                    f"{res.liquidation.net_after_tax_wealth:.2f}",
                ]
            )
    return md_path, csv_path
