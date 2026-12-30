"""Terminal table, formula-safe CSV history, JSON, and offline HTML renderers."""

from __future__ import annotations

import csv
import html
import json
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from prism_v2.etf_monitor.contracts import (
    EtfCategory,
    EtfSnapshot,
    INavStatus,
    MonitorReport,
    MonitorValidationError,
    MonitorVerdict,
)

SortKey = Literal["verdict", "premium", "turnover", "preset"]

_VERDICT_DISPLAY_ORDER: dict[MonitorVerdict, int] = {
    MonitorVerdict.OVERPRICED_BLOCK: 0,
    MonitorVerdict.DISCOUNT_ALERT: 1,
    MonitorVerdict.ILLIQUID_OR_WIDE: 2,
    MonitorVerdict.UNVERIFIED_INAV: 3,
    MonitorVerdict.FETCH_FAILED: 4,
    MonitorVerdict.FAIR_LIQUID: 5,
}

_CSV_COLUMNS: tuple[str, ...] = (
    "fetched_at_ist",
    "mode",
    "symbol",
    "asset_description",
    "category",
    "ltp",
    "live_inav",
    "inav_status",
    "premium_pct",
    "t1_nav",
    "t1_nav_date",
    "t1_nav_premium_pct",
    "spread_pct",
    "top5_ask_notional",
    "impact_cost_pct",
    "daily_turnover_inr",
    "traded_volume",
    "exchange_timestamp_raw",
    "verdict",
    "reasons",
    "error",
)


def sort_snapshots(
    snapshots: Sequence[EtfSnapshot],
    *,
    sort_by: SortKey = "verdict",
) -> tuple[EtfSnapshot, ...]:
    """Deterministically order ETF snapshots by alert verdict, premium, turnover, or preset."""
    if sort_by == "preset":
        return tuple(snapshots)
    if sort_by == "verdict":
        return tuple(
            sorted(
                snapshots,
                key=lambda s: (
                    _VERDICT_DISPLAY_ORDER[s.verdict],
                    -(abs(s.premium_pct) if s.premium_pct is not None else -1.0),
                    s.symbol,
                ),
            )
        )
    if sort_by == "premium":
        return tuple(
            sorted(
                snapshots,
                key=lambda s: (
                    0 if s.premium_pct is not None else 1,
                    -(s.premium_pct if s.premium_pct is not None else 0.0),
                    s.symbol,
                ),
            )
        )
    if sort_by == "turnover":
        return tuple(
            sorted(
                snapshots,
                key=lambda s: (
                    0 if s.daily_turnover_inr is not None else 1,
                    -(s.daily_turnover_inr if s.daily_turnover_inr is not None else 0.0),
                    s.symbol,
                ),
            )
        )
    raise MonitorValidationError(f"Unsupported sort_by value: {sort_by!r}")


def _csv_safe_cell(text: str) -> str:
    stripped = text.lstrip()
    if text and (
        text[0] in ("=", "+", "-", "@", "\t", "\r")
        or (stripped and stripped[0] in ("=", "+", "-", "@", "\t", "\r"))
    ):
        return f"'{text}"
    return text


def validate_output_path(raw_path: Path | str, *, ensure_parent: bool = True) -> Path:
    """Validate output file path rejecting empty strings, directories, and ancestor symlinks."""
    raw_str = str(raw_path)
    if not raw_str or raw_str != raw_str.strip() or raw_str in {".", ".."}:
        raise MonitorValidationError(f"Invalid output file path: {raw_path!r}")
    path = Path(raw_str) if isinstance(raw_path, str) else raw_path
    if not path.parts or path.name in {"", ".", ".."}:
        raise MonitorValidationError(f"Invalid output file path: {raw_path!r}")
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            raise MonitorValidationError(f"Refusing symlink output path or ancestor: {candidate}")
    if path.exists() and path.is_dir():
        raise MonitorValidationError(f"Output path points to a directory: {path}")
    if ensure_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _fmt_spread_cell(snap: EtfSnapshot) -> str:
    d = snap.depth
    if d is None:
        return "N/A"
    if d.best_bid is not None and d.best_ask is not None and d.best_ask < d.best_bid:
        return "CROSSED"
    if d.spread_pct is None:
        return "N/A"
    return f"{d.spread_pct * 100.0:.2f}%"


def format_monitor_table(report: MonitorReport, *, sort_by: SortKey = "verdict") -> str:
    """Render high-signal zero-credential ETF premium & liquidity table."""
    ordered = sort_snapshots(report.snapshots, sort_by=sort_by)
    ts_str = report.fetched_at_ist.strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [
        "=" * 134,
        f"  PRISM-V2 PUBLIC NSE ETF MONITOR | Mode: {report.mode} | Fetched: {ts_str}",
        "  (Zero Broker Keys Required | Live iNAV strictly separated from [T-1 NAV])",
        "-" * 134,
        f"  {'Symbol':<11} | {'Category':<14} | {'LTP (₹)':>9} | {'Live iNAV':>9} | "
        f"{'Prem %':>8} | {'[T-1 NAV]':>17} | {'Spread':>7} | {'Impact':>7} | "
        f"{'Turn (Cr)':>9} | {'Verdict':<16} | Reasons",
        "-" * 134,
    ]

    for s in ordered:
        ltp_s = f"{s.ltp:,.2f}" if s.ltp is not None else "N/A"
        inav_s = (
            f"{s.live_inav:,.2f}"
            if s.inav_status == INavStatus.LIVE_INAV and s.live_inav is not None
            else "N/A"
        )
        prem_s = f"{s.premium_pct:+.2%}" if s.premium_pct is not None else "N/A"
        if s.t1_nav is not None and s.t1_nav_premium_pct is not None:
            t1_s = f"{s.t1_nav:,.2f}({s.t1_nav_premium_pct:+.1%})"
        elif s.t1_nav is not None:
            t1_s = f"{s.t1_nav:,.2f}"
        else:
            t1_s = "N/A"
        spr_s = _fmt_spread_cell(s)
        imp_s = f"{s.impact_cost_pct * 100.0:.2f}%" if s.impact_cost_pct is not None else "N/A"
        turn_s = (
            f"{s.daily_turnover_inr / 1e7:,.2f}" if s.daily_turnover_inr is not None else "N/A"
        )
        reason_s = "; ".join(s.reasons)
        lines.append(
            f"  {s.symbol:<11} | {s.category.value:<14} | {ltp_s:>9} | {inav_s:>9} | "
            f"{prem_s:>8} | {t1_s:>17} | {spr_s:>7} | {imp_s:>7} | "
            f"{turn_s:>9} | {s.verdict.value:<16} | {reason_s}"
        )

    lines.append("-" * 134)
    counts = {v: sum(1 for s in ordered if s.verdict == v) for v in MonitorVerdict}
    summary_str = " | ".join(f"{v.value}={cnt}" for v, cnt in counts.items() if cnt > 0)
    lines.append(f"  Summary: {summary_str or '(none)'}")
    for warn in report.warnings:
        lines.append(f"  [WARN] {warn}")
    lines.append("=" * 134)
    return "\n".join(lines)


def _snapshot_to_json_dict(snap: EtfSnapshot) -> dict[str, object]:
    depth_dict: dict[str, object] | None = None
    if snap.depth is not None:
        depth_dict = {
            "best_bid": snap.depth.best_bid,
            "best_ask": snap.depth.best_ask,
            "spread_pct": snap.depth.spread_pct,
            "top5_ask_notional": snap.depth.top5_ask_notional,
        }
    return {
        "symbol": snap.symbol,
        "asset_description": snap.asset_description,
        "category": snap.category.value,
        "ltp": snap.ltp,
        "live_inav": snap.live_inav,
        "inav_status": snap.inav_status.value,
        "premium_pct": snap.premium_pct,
        "t1_nav": snap.t1_nav,
        "t1_nav_date": snap.t1_nav_date,
        "t1_nav_premium_pct": snap.t1_nav_premium_pct,
        "depth": depth_dict,
        "impact_cost_pct": snap.impact_cost_pct,
        "daily_turnover_inr": snap.daily_turnover_inr,
        "traded_volume": snap.traded_volume,
        "exchange_timestamp_raw": snap.exchange_timestamp_raw,
        "fetched_at_ist": snap.fetched_at_ist.isoformat(),
        "verdict": snap.verdict.value,
        "reasons": list(snap.reasons),
        "error": snap.error,
    }


def format_monitor_json(report: MonitorReport, *, sort_by: SortKey = "verdict") -> str:
    """Serialize MonitorReport cleanly to strict JSON with allow_nan=False."""
    ordered = sort_snapshots(report.snapshots, sort_by=sort_by)
    payload = {
        "fetched_at_ist": report.fetched_at_ist.isoformat(),
        "mode": report.mode,
        "warnings": list(report.warnings),
        "snapshots": [_snapshot_to_json_dict(s) for s in ordered],
    }
    return json.dumps(payload, indent=2, allow_nan=False)


def append_monitor_csv(
    report: MonitorReport,
    csv_path: Path,
    *,
    sort_by: SortKey = "preset",
) -> int:
    """Append snapshot rows cleanly to CSV with formula-injection neutralization."""
    target = validate_output_path(csv_path, ensure_parent=True)
    ordered = sort_snapshots(report.snapshots, sort_by=sort_by)

    with target.open("a+", encoding="utf-8", newline="") as handle:
        handle.seek(0, os.SEEK_END)
        writer = csv.writer(handle)
        if handle.tell() == 0:
            writer.writerow(_CSV_COLUMNS)
        for s in ordered:
            spr = (
                f"{s.depth.spread_pct:.6f}"
                if s.depth is not None and s.depth.spread_pct is not None
                else ""
            )
            ask_notional = f"{s.depth.top5_ask_notional:.2f}" if s.depth is not None else ""
            writer.writerow(
                [
                    _csv_safe_cell(s.fetched_at_ist.isoformat()),
                    _csv_safe_cell(report.mode),
                    _csv_safe_cell(s.symbol),
                    _csv_safe_cell(s.asset_description),
                    _csv_safe_cell(s.category.value),
                    f"{s.ltp:.4f}" if s.ltp is not None else "",
                    f"{s.live_inav:.4f}" if s.live_inav is not None else "",
                    _csv_safe_cell(s.inav_status.value),
                    f"{s.premium_pct:.6f}" if s.premium_pct is not None else "",
                    f"{s.t1_nav:.4f}" if s.t1_nav is not None else "",
                    _csv_safe_cell(s.t1_nav_date or ""),
                    f"{s.t1_nav_premium_pct:.6f}" if s.t1_nav_premium_pct is not None else "",
                    spr,
                    ask_notional,
                    f"{s.impact_cost_pct:.6f}" if s.impact_cost_pct is not None else "",
                    f"{s.daily_turnover_inr:.2f}" if s.daily_turnover_inr is not None else "",
                    str(s.traded_volume) if s.traded_volume is not None else "",
                    _csv_safe_cell(s.exchange_timestamp_raw or ""),
                    _csv_safe_cell(s.verdict.value),
                    _csv_safe_cell("; ".join(s.reasons)),
                    _csv_safe_cell(s.error or ""),
                ]
            )
    return len(ordered)


_STATIC_FILTER_JS = """
(function() {
  var verdictSel = document.getElementById("filter-verdict");
  var catSel = document.getElementById("filter-category");
  var searchIn = document.getElementById("filter-search");
  var countEl = document.getElementById("visible-count");
  var rows = Array.prototype.slice.call(document.querySelectorAll("tr.etf-row"));
  function applyFilters() {
    var v = verdictSel ? verdictSel.value : "ALL";
    var c = catSel ? catSel.value : "ALL";
    var q = searchIn ? searchIn.value.trim().toUpperCase() : "";
    var visibleCount = 0;
    rows.forEach(function(row) {
      var okV = (v === "ALL") || (row.dataset.verdict === v);
      var okC = (c === "ALL") || (row.dataset.category === c);
      var okQ = (!q) || ((row.dataset.symbol || "").indexOf(q) !== -1);
      var show = okV && okC && okQ;
      row.classList.toggle("hidden-row", !show);
      if (show) { visibleCount += 1; }
    });
    if (countEl) { countEl.textContent = String(visibleCount); }
  }
  if (verdictSel) { verdictSel.addEventListener("change", applyFilters); }
  if (catSel) { catSel.addEventListener("change", applyFilters); }
  if (searchIn) { searchIn.addEventListener("input", applyFilters); }
})();
"""


def _esc(val: object) -> str:
    return html.escape(str(val), quote=True)


def render_monitor_html(report: MonitorReport, *, sort_by: SortKey = "verdict") -> str:
    """Render an offline self-contained XSS-safe HTML dashboard snapshot."""
    ordered = sort_snapshots(report.snapshots, sort_by=sort_by)
    ts_str = _esc(report.fetched_at_ist.strftime("%Y-%m-%d %H:%M:%S %Z"))
    mode_str = _esc(report.mode)

    total = len(ordered)
    overpriced = sum(1 for s in ordered if s.verdict == MonitorVerdict.OVERPRICED_BLOCK)
    discount = sum(1 for s in ordered if s.verdict == MonitorVerdict.DISCOUNT_ALERT)
    illiquid = sum(1 for s in ordered if s.verdict == MonitorVerdict.ILLIQUID_OR_WIDE)
    unverified = sum(1 for s in ordered if s.verdict == MonitorVerdict.UNVERIFIED_INAV)
    failed = sum(1 for s in ordered if s.verdict == MonitorVerdict.FETCH_FAILED)
    fair = sum(1 for s in ordered if s.verdict == MonitorVerdict.FAIR_LIQUID)

    row_parts: list[str] = []
    for s in ordered:
        prem_pct = f"{s.premium_pct:+.2%}" if s.premium_pct is not None else "N/A"
        bar_w = (
            min(100.0, max(4.0, abs(s.premium_pct) * 250.0))
            if s.premium_pct is not None
            else 0.0
        )
        bar_cls = "bar-neutral"
        if s.premium_pct is not None and s.premium_pct > 0.025:
            bar_cls = "bar-hot"
        elif s.premium_pct is not None and s.premium_pct < -0.025:
            bar_cls = "bar-cool"
        elif s.premium_pct is not None:
            bar_cls = "bar-ok"

        ltp_txt = f"₹{s.ltp:,.2f}" if s.ltp is not None else "N/A"
        inav_txt = (
            f"₹{s.live_inav:,.2f}"
            if s.inav_status == INavStatus.LIVE_INAV and s.live_inav is not None
            else "N/A"
        )
        t1_txt = (
            f"₹{s.t1_nav:,.2f} ({s.t1_nav_premium_pct:+.1%})"
            if s.t1_nav is not None and s.t1_nav_premium_pct is not None
            else (f"₹{s.t1_nav:,.2f}" if s.t1_nav is not None else "N/A")
        )
        turn_txt = (
            f"₹{s.daily_turnover_inr / 1e7:,.2f} Cr"
            if s.daily_turnover_inr is not None
            else "N/A"
        )
        imp_txt = f"{s.impact_cost_pct * 100.0:.2f}%" if s.impact_cost_pct is not None else "N/A"
        verdict_cls = f"badge-{_esc(s.verdict.value.lower())}"
        reasons_txt = _esc("; ".join(s.reasons))

        row_parts.append(
            f'<tr class="etf-row" data-symbol="{_esc(s.symbol)}" '
            f'data-category="{_esc(s.category.value)}" '
            f'data-verdict="{_esc(s.verdict.value)}">'
            f'<td><strong>{_esc(s.symbol)}</strong>'
            f'<div class="sub">{_esc(s.asset_description)}</div></td>'
            f'<td>{_esc(s.category.value)}</td>'
            f'<td class="num">{_esc(ltp_txt)}</td>'
            f'<td class="num">{_esc(inav_txt)}</td>'
            f'<td class="num"><div>{_esc(prem_pct)}</div>'
            f'<div class="bar-track"><div class="bar-fill {bar_cls}" '
            f'style="width:{bar_w:.1f}%"></div></div></td>'
            f'<td class="num">{_esc(t1_txt)}</td>'
            f'<td class="num">{_esc(_fmt_spread_cell(s))}</td>'
            f'<td class="num">{_esc(imp_txt)}</td>'
            f'<td class="num">{_esc(turn_txt)}</td>'
            f'<td><span class="badge {verdict_cls}">{_esc(s.verdict.value)}</span></td>'
            f'<td class="reasons">{reasons_txt}</td>'
            "</tr>"
        )

    verdict_opts = "".join(
        f'<option value="{_esc(v.value)}">{_esc(v.value)}</option>' for v in MonitorVerdict
    )
    cat_opts = "".join(
        f'<option value="{_esc(c.value)}">{_esc(c.value)}</option>' for c in EtfCategory
    )
    warn_html = ""
    if report.warnings:
        items = "".join(f"<li>{_esc(w)}</li>" for w in report.warnings)
        warn_html = f'<section class="warnings"><h3>Warnings</h3><ul>{items}</ul></section>'

    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="en">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            "<title>Prism-V2 NSE ETF Premium & Liquidity Monitor</title>",
            "<style>",
            "body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;"
            "margin:0;padding:24px;line-height:1.4;}",
            ".wrap{max-width:1380px;margin:0 auto;}",
            "h1{margin:0 0 6px;font-size:1.5rem;color:#f8fafc;}",
            ".meta{color:#94a3b8;font-size:0.9rem;margin-bottom:20px;}",
            ".cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));"
            "gap:12px;margin-bottom:18px;}",
            ".card{background:#1e293b;border:1px solid #334155;"
            "border-radius:10px;padding:12px 14px;}",
            ".card .lbl{font-size:0.75rem;color:#94a3b8;text-transform:uppercase;}",
            ".card .val{font-size:1.4rem;font-weight:700;margin-top:4px;"
            "font-variant-numeric:tabular-nums;}",
            ".controls{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:14px;}",
            "select,input{background:#1e293b;color:#f8fafc;border:1px solid #475569;"
            "border-radius:6px;padding:6px 10px;font-size:0.9rem;}",
            "table{width:100%;border-collapse:collapse;background:#1e293b;border-radius:10px;"
            "overflow:hidden;font-size:0.88rem;}",
            "th{background:#0b1220;color:#cbd5e1;text-align:left;padding:10px;font-weight:600;}",
            "td{padding:10px;border-top:1px solid #334155;vertical-align:top;}",
            ".num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;}",
            ".sub{color:#94a3b8;font-size:0.76rem;max-width:220px;}",
            ".reasons{font-size:0.78rem;color:#cbd5e1;max-width:260px;}",
            ".hidden-row{display:none;}",
            ".bar-track{width:84px;height:6px;background:#334155;"
            "border-radius:4px;margin-left:auto;margin-top:4px;}",
            ".bar-fill{height:100%;border-radius:4px;}",
            ".bar-hot{background:#ef4444;}.bar-cool{background:#38bdf8;}"
            ".bar-ok{background:#22c55e;}.bar-neutral{background:#64748b;}",
            ".badge{display:inline-block;padding:3px 8px;border-radius:999px;"
            "font-size:0.75rem;font-weight:600;}",
            ".badge-overpriced_block{background:#7f1d1d;color:#fecaca;}",
            ".badge-discount_alert{background:#0c4a6e;color:#bae6fd;}",
            ".badge-illiquid_or_wide{background:#78350f;color:#fde68a;}",
            ".badge-unverified_inav{background:#334155;color:#e2e8f0;}",
            ".badge-fetch_failed{background:#4c1d95;color:#ddd6fe;}",
            ".badge-fair_liquid{background:#14532d;color:#bbf7d0;}",
            ".warnings{margin-top:16px;padding:12px;background:#451a03;border:1px solid #92400e;"
            "border-radius:8px;color:#fde68a;}",
            "</style>",
            "</head>",
            "<body>",
            '<div class="wrap">',
            "<h1>Prism-V2 NSE ETF Premium &amp; Liquidity Monitor</h1>",
            f'<div class="meta">Mode: {mode_str} | Fetched: {ts_str} | '
            "Zero broker keys required | Live iNAV strictly isolated from [T-1 NAV]</div>",
            '<div class="cards">',
            f'<div class="card"><div class="lbl">Scanned</div><div class="val">{total}</div></div>',
            f'<div class="card"><div class="lbl">Overpriced Block</div>'
            f'<div class="val">{overpriced}</div></div>',
            f'<div class="card"><div class="lbl">Discount Alert</div>'
            f'<div class="val">{discount}</div></div>',
            f'<div class="card"><div class="lbl">Illiquid / Wide</div>'
            f'<div class="val">{illiquid}</div></div>',
            f'<div class="card"><div class="lbl">Unverified iNAV</div>'
            f'<div class="val">{unverified}</div></div>',
            f'<div class="card"><div class="lbl">Fetch Failed</div>'
            f'<div class="val">{failed}</div></div>',
            f'<div class="card"><div class="lbl">Fair &amp; Liquid</div>'
            f'<div class="val">{fair}</div></div>',
            "</div>",
            '<div class="controls">',
            '<label>Verdict <select id="filter-verdict"><option value="ALL">ALL</option>'
            f"{verdict_opts}</select></label>",
            '<label>Category <select id="filter-category"><option value="ALL">ALL</option>'
            f"{cat_opts}</select></label>",
            '<label>Search <input id="filter-search" type="search" placeholder="Symbol"></label>',
            f'<span>Showing <strong id="visible-count">{total}</strong> of {total}</span>',
            "</div>",
            "<table><thead><tr>"
            '<th>Symbol</th><th>Category</th><th class="num">LTP</th>'
            '<th class="num">Live iNAV</th><th class="num">Live Prem %</th>'
            '<th class="num">[T-1 NAV]</th><th class="num">Spread</th>'
            '<th class="num">Impact</th><th class="num">Turnover</th>'
            "<th>Verdict</th><th>Reasons</th>"
            "</tr></thead><tbody>",
            *row_parts,
            "</tbody></table>",
            warn_html,
            "</div>",
            f"<script>{_STATIC_FILTER_JS}</script>",
            "</body>",
            "</html>",
        ]
    )


def write_monitor_html(
    report: MonitorReport,
    html_path: Path,
    *,
    sort_by: SortKey = "verdict",
) -> Path:
    """Write self-contained HTML monitor snapshot atomically to html_path."""
    target = validate_output_path(html_path, ensure_parent=True)
    rendered = render_monitor_html(report, sort_by=sort_by)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=".prism_monitor_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(rendered)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target
