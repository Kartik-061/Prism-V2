"""Core CLI command handlers cleanly decoupled from argparse and terminal I/O."""

from __future__ import annotations

import contextlib
import csv
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from pathlib import Path

from prism_v2.handoff_cli.context import (
    CliProviders,
    DepositResult,
    HandoffError,
    HarvestResult,
    ImportLotsResult,
    RecordFillResult,
    StatusResult,
    TicketResult,
    _default_quote_factory,
    collect_sensitive_values,
    extract_config_file_secrets,
    format_safe_error,
    resolve_db_path,
)
from prism_v2.handoff_cli.formatter import (
    format_pending_harvest_reminders,
    format_verification_banner,
)
from prism_v2.market_data.contracts import (
    INavSnapshot,
    QuoteSnapshot,
    QuoteSource,
    TaxCategory,
)
from prism_v2.market_data.universe import normalize_symbol
from prism_v2.rebalancer.allocator import plan_rebalance
from prism_v2.rebalancer.contracts import (
    QuoteSourceError,
    RebalanceConfig,
    RebalanceValidationError,
    SleeveVariant,
    resolve_target_weights,
)
from prism_v2.tax_ledger.contracts import (
    DematLotImport,
    FillRequest,
    HarvestPlan,
    TaxPolicy,
)
from prism_v2.tax_ledger.harvester import plan_march_harvest
from prism_v2.tax_ledger.sqlite_store import MAX_MONETARY_AMOUNT
from prism_v2.tax_ledger.tax_rules import indian_fy, is_long_term

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_CSV_BYTES = 10 * 1024 * 1024


def _parse_csv_lots(csv_path: Path) -> list[DematLotImport]:
    if csv_path.is_symlink():
        raise HandoffError("CSV_INVALID", f"Refusing symlink CSV path: {csv_path}")
    if not csv_path.exists() or not csv_path.is_file():
        raise HandoffError("CSV_NOT_FOUND", f"Lot import CSV not found: {csv_path}")
    if csv_path.stat().st_size > _MAX_CSV_BYTES:
        raise HandoffError(
            "CSV_INVALID", f"Lot import CSV exceeds maximum size ({_MAX_CSV_BYTES} bytes)"
        )

    required = {"symbol", "acquired_date", "shares", "unit_cost"}
    lots: list[DematLotImport] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise HandoffError("CSV_INVALID", "Lot import CSV has no header row")
        header = {name.strip() for name in reader.fieldnames if name is not None}
        missing = required - header
        if missing:
            raise HandoffError(
                "CSV_INVALID",
                f"Lot import CSV missing required columns: {sorted(missing)}",
            )
        for line_no, raw_row in enumerate(reader, start=2):
            if None in raw_row or any(v is None for v in raw_row.values()):
                raise HandoffError(
                    "CSV_INVALID",
                    f"Malformed CSV row {line_no}: column count mismatch",
                )
            row = {
                k.strip(): v.strip()
                for k, v in raw_row.items()
                if k is not None and v is not None
            }
            if not any(row.values()):
                continue
            try:
                raw_date = row["acquired_date"]
                if not _ISO_DATE_RE.fullmatch(raw_date):
                    raise ValueError(f"Expected YYYY-MM-DD date, got {raw_date!r}")
                acq_date = date.fromisoformat(raw_date)
                shares_str = row["shares"]
                if not (shares_str.isascii() and shares_str.isdigit()):
                    raise ValueError(f"Invalid ASCII integer shares: {shares_str!r}")
                shares = int(shares_str)
                unit_cost = float(row["unit_cost"])
                if not math.isfinite(unit_cost) or unit_cost <= 0.0:
                    raise ValueError(f"Invalid unit_cost: {row['unit_cost']!r}")
            except ValueError as exc:
                raise HandoffError(
                    "CSV_INVALID", f"Invalid CSV row {line_no}: {exc}"
                ) from exc
            lots.append(
                DematLotImport(
                    symbol=row["symbol"],
                    acquired_date=acq_date,
                    shares=shares,
                    unit_cost=unit_cost,
                    notes=row.get("notes", ""),
                )
            )
    if not lots:
        raise HandoffError("CSV_EMPTY", f"No Demat lots found in {csv_path}")
    return lots


def run_deposit(
    *,
    db_path: Path | str | None,
    tx_date: date | None = None,
    amount: float,
    external_ref: str | None = None,
    notes: str = "",
    providers: CliProviders | None = None,
) -> DepositResult:
    """Record a standalone cash deposit into SqliteTaxLedger."""
    deps = providers or CliProviders()
    secrets = collect_sensitive_values(deps)
    effective_date = deps.today_fn() if tx_date is None else tx_date
    try:
        resolved_db = resolve_db_path(db_path)
        with contextlib.closing(deps.ledger_factory(resolved_db)) as ledger:
            tx_id = ledger.record_cash_deposit(
                effective_date,
                amount,
                external_ref=external_ref,
                notes=notes,
            )
            cash_after = ledger.get_portfolio_state().cash_balance
            return DepositResult(
                tx_id=tx_id,
                tx_date=effective_date,
                amount=float(amount),
                cash_balance_after=cash_after,
                db_path=resolved_db,
            )
    except HandoffError:
        raise
    except Exception as exc:
        raise HandoffError(
            "DEPOSIT_FAILED", format_safe_error(exc, secrets), exit_code=1
        ) from exc


def run_import_lots(
    *,
    db_path: Path | str | None,
    csv_path: Path,
    as_of_date: date | None = None,
    external_ref: str | None = None,
    providers: CliProviders | None = None,
) -> ImportLotsResult:
    """Validate and atomically import Demat lots from CSV without altering cash_balance."""
    deps = providers or CliProviders()
    secrets = collect_sensitive_values(deps)
    cutoff = deps.today_fn() if as_of_date is None else as_of_date
    try:
        resolved_db = resolve_db_path(db_path)
        lots = _parse_csv_lots(csv_path)
        with contextlib.closing(deps.ledger_factory(resolved_db)) as ledger:
            count = ledger.import_demat_lots(
                lots, external_ref=external_ref, as_of_date=cutoff
            )
            state = ledger.get_portfolio_state()
            return ImportLotsResult(
                imported_count=count,
                as_of_date=cutoff,
                cash_balance=state.cash_balance,
                holdings=state.holdings,
                db_path=resolved_db,
            )
    except HandoffError:
        raise
    except Exception as exc:
        raise HandoffError(
            "IMPORT_FAILED", format_safe_error(exc, secrets), exit_code=1
        ) from exc


def run_record_fill(
    *,
    db_path: Path | str | None,
    fill: FillRequest,
    deposit_amount: float = 0.0,
    harvest_plan_id: int | None = None,
    allow_negative_cash: bool = False,
    providers: CliProviders | None = None,
) -> RecordFillResult:
    """Atomically record optional cash deposit, BUY/SELL fill, and harvest plan update."""
    deps = providers or CliProviders()
    secrets = collect_sensitive_values(deps)
    try:
        resolved_db = resolve_db_path(db_path)
        canon_sym = normalize_symbol(fill.symbol)
        fill_warnings: list[str] = []
        with contextlib.closing(deps.ledger_factory(resolved_db)) as ledger:
            if fill.side == "BUY" and harvest_plan_id is None:
                active_awaiting = ledger.list_harvest_plans(status="SOLD_AWAITING_REBUY")
                for row in active_awaiting:
                    if str(row["symbol"]) == canon_sym and row["sell_tx_id"] is not None:
                        tx_row = ledger.connection.execute(
                            "SELECT tx_date FROM transactions WHERE id = ?",
                            (int(str(row["sell_tx_id"])),),
                        ).fetchone()
                        if (
                            tx_row is not None
                            and str(tx_row["tx_date"]) == fill.trade_date.isoformat()
                        ):
                            fill_warnings.append(
                                f"WARNING: Same-day BUY on {canon_sym} while harvest plan "
                                f"#{row['id']} is SOLD_AWAITING_REBUY today risks broker "
                                "intraday netting"
                            )

            tx_id, gains = ledger.record_fill_atomic(
                fill,
                deposit_amount=deposit_amount,
                harvest_plan_id=harvest_plan_id,
                allow_negative_cash=allow_negative_cash,
            )
            state = ledger.get_portfolio_state()
            harvest_status: str | None = None
            if harvest_plan_id is not None:
                rows = ledger.list_harvest_plans()
                for row in rows:
                    if int(str(row["id"])) == harvest_plan_id:
                        harvest_status = str(row["status"])
                        break
            return RecordFillResult(
                tx_id=tx_id,
                side=fill.side,
                symbol=canon_sym,
                shares=fill.shares,
                fill_price=fill.fill_price,
                statutory_cost=fill.statutory_cost,
                cash_balance_after=state.cash_balance,
                realized_gains=tuple(gains),
                harvest_plan_id=harvest_plan_id,
                harvest_status=harvest_status,
                db_path=resolved_db,
                warnings=tuple(fill_warnings),
            )
    except HandoffError:
        raise
    except Exception as exc:
        raise HandoffError(
            "RECORD_FILL_FAILED", format_safe_error(exc, secrets), exit_code=1
        ) from exc


def _safe_connect_diagnostic(q_client: object, secrets: Sequence[str]) -> str | None:
    parts: list[str] = []
    for attr in ("last_connect_error", "last_quote_error"):
        raw = getattr(q_client, attr, None)
        if isinstance(raw, str) and raw.strip():
            cleaned = format_safe_error(raw, secrets)
            if cleaned not in parts:
                parts.append(cleaned)
    return "; ".join(parts) if parts else None


def _collect_preinit_secrets(
    deps: CliProviders,
    config_path: Path | None,
    allow_sibling_config: bool,
    *,
    offline: bool = False,
) -> list[str]:
    secrets = list(collect_sensitive_values(deps))
    if not offline and (
        config_path is not None or deps.quote_client_factory is _default_quote_factory
    ):
        secrets.extend(extract_config_file_secrets(config_path, allow_sibling_config))
    return secrets


def _sanitize_quotes_warnings(
    quotes: Mapping[str, QuoteSnapshot], secrets: Sequence[str]
) -> dict[str, QuoteSnapshot]:
    sanitized: dict[str, QuoteSnapshot] = {}
    for sym, snap in quotes.items():
        if snap.warning:
            sanitized[sym] = replace(snap, warning=format_safe_error(snap.warning, secrets))
        else:
            sanitized[sym] = snap
    return sanitized


def run_status(
    *,
    db_path: Path | str | None,
    variant: SleeveVariant = "default_liquidcase",
    custom_weights: Mapping[str, float] | None = None,
    financial_year: str | None = None,
    external_ltcg_used: float = 0.0,
    offline: bool = False,
    config_path: Path | None = None,
    allow_sibling_config: bool = True,
    providers: CliProviders | None = None,
) -> StatusResult:
    """Summarize holdings, LTCG/STCG buckets, drift weights, harvests, and FY taxes."""
    deps = providers or CliProviders()
    secrets = _collect_preinit_secrets(
        deps, config_path, allow_sibling_config, offline=offline
    )
    as_of = deps.today_fn()
    target_fy = indian_fy(as_of) if financial_year is None else financial_year

    try:
        resolved_db = resolve_db_path(db_path)
        weights = resolve_target_weights(variant, custom_weights=custom_weights)
        with contextlib.closing(deps.ledger_factory(resolved_db)) as ledger:
            state = ledger.get_portfolio_state()
            pending = tuple(ledger.list_harvest_plans(status="SOLD_AWAITING_REBUY"))
            fy_summary = ledger.summarize_fy_taxes(
                target_fy, external_ltcg_used=external_ltcg_used
            )

        ltcg_shares: dict[str, int] = {}
        stcg_shares: dict[str, int] = {}
        cost_basis: dict[str, float] = {}
        for lot in state.open_lots:
            cost_basis[lot.symbol] = (
                cost_basis.get(lot.symbol, 0.0) + lot.remaining_shares * lot.unit_cost
            )
            if lot.tax_category == TaxCategory.DEBT_50AA:
                stcg_shares[lot.symbol] = stcg_shares.get(lot.symbol, 0) + lot.remaining_shares
            elif lot.acquired_date <= as_of and is_long_term(lot.acquired_date, as_of):
                ltcg_shares[lot.symbol] = ltcg_shares.get(lot.symbol, 0) + lot.remaining_shares
            else:
                stcg_shares[lot.symbol] = stcg_shares.get(lot.symbol, 0) + lot.remaining_shares

        quotes: dict[str, QuoteSnapshot] = {}
        current_weights: dict[str, float] = {}
        drift_by_symbol: dict[str, float] = {}
        banner: str | None = None
        if not offline:
            symbols = sorted(set(weights) | set(state.holdings))
            q_client = deps.quote_client_factory(config_path, allow_sibling_config)
            secrets.extend(collect_sensitive_values(deps, q_client))
            quotes = _sanitize_quotes_warnings(
                q_client.get_all_quotes(symbols, include_depth=False), secrets
            )
            banner = format_verification_banner(
                quotes,
                symbols,
                show_inav=False,
                connect_diagnostic=_safe_connect_diagnostic(q_client, secrets),
            )
            values: dict[str, float] = {}
            all_valued = True
            for sym in symbols:
                sh = state.holdings.get(sym, 0)
                if sh <= 0:
                    values[sym] = 0.0
                    continue
                snap = quotes.get(sym)
                if snap is None or snap.ltp is None:
                    all_valued = False
                    break
                values[sym] = sh * float(snap.ltp)
            total_nav = sum(values.values()) + state.cash_balance
            if all_valued and total_nav > 0.0:
                for sym in symbols:
                    cw = values[sym] / total_nav
                    current_weights[sym] = cw
                    drift_by_symbol[sym] = cw - weights.get(sym, 0.0)

        policy = TaxPolicy()
        headroom = max(
            0.0,
            policy.sec112a_annual_exemption
            - external_ltcg_used
            - max(0.0, fy_summary.raw_eq_112a_ltcg),
        )
        return StatusResult(
            as_of_date=as_of,
            db_path=resolved_db,
            cash_balance=state.cash_balance,
            holdings=state.holdings,
            ltcg_shares_by_symbol=ltcg_shares,
            stcg_shares_by_symbol=stcg_shares,
            cost_basis_by_symbol=cost_basis,
            pending_harvest_rebuys=pending,
            fy_summary=fy_summary,
            sec112a_headroom_remaining=headroom,
            target_weights=weights,
            quotes=quotes,
            current_weights=current_weights,
            drift_by_symbol=drift_by_symbol,
            verification_banner=banner,
        )
    except HandoffError:
        raise
    except Exception as exc:
        raise HandoffError(
            "STATUS_FAILED", format_safe_error(exc, secrets), exit_code=1
        ) from exc


def run_ticket(
    *,
    db_path: Path | str | None,
    deposit_amount: float = 20_000.0,
    cash_already_deposited: bool = False,
    variant: SleeveVariant = "default_liquidcase",
    custom_weights: Mapping[str, float] | None = None,
    mon100_inav_override: float | None = None,
    strict_inav: bool = False,
    allow_missing_depth: bool = False,
    enable_ltcg_trim: bool = True,
    config_path: Path | None = None,
    allow_sibling_config: bool = True,
    providers: CliProviders | None = None,
) -> TicketResult:
    """Fetch live quotes + MON100 iNAV, verify live status, and plan manual CNC tickets."""
    deps = providers or CliProviders()
    secrets = _collect_preinit_secrets(deps, config_path, allow_sibling_config)
    as_of = deps.today_fn()
    banner: str | None = None

    try:
        resolved_db = resolve_db_path(db_path)
        if (
            isinstance(deposit_amount, bool)
            or not isinstance(deposit_amount, (int, float))
            or not math.isfinite(deposit_amount)
            or deposit_amount < 0.0
            or deposit_amount > MAX_MONETARY_AMOUNT
        ):
            raise ValueError(
                f"deposit_amount must be finite in [0, {MAX_MONETARY_AMOUNT:g}], "
                f"got {deposit_amount!r}"
            )

        weights = resolve_target_weights(variant, custom_weights=custom_weights)
        with contextlib.closing(deps.ledger_factory(resolved_db)) as ledger:
            state = ledger.get_portfolio_state()

        all_symbols = sorted(
            {sym for sym, w in weights.items() if w > 0.0}
            | {sym for sym, sh in state.holdings.items() if sh > 0}
        )
        q_client = deps.quote_client_factory(config_path, allow_sibling_config)
        secrets.extend(collect_sensitive_values(deps, q_client))
        quotes = _sanitize_quotes_warnings(
            q_client.get_all_quotes(all_symbols, include_depth=True), secrets
        )

        inav_client = deps.inav_client_factory()
        mon100_inav: INavSnapshot = inav_client.fetch_inav(
            manual_override=mon100_inav_override
        )
        if mon100_inav.error:
            mon100_inav = replace(
                mon100_inav, error=format_safe_error(mon100_inav.error, secrets)
            )
        banner = format_verification_banner(
            quotes,
            all_symbols,
            mon100_inav=mon100_inav,
            show_inav=True,
            connect_diagnostic=_safe_connect_diagnostic(q_client, secrets),
        )

        present_canon: set[str] = set()
        for q_key in quotes:
            with contextlib.suppress(Exception):
                present_canon.add(normalize_symbol(q_key))
        missing_syms = [s for s in all_symbols if s not in present_canon]
        if missing_syms:
            raise HandoffError(
                "QUOTE_SOURCE_BLOCKED",
                f"Missing QuoteSnapshot for required symbol(s): {missing_syms}",
                exit_code=2,
                banner=banner,
            )

        effective_deposit = 0.0 if cash_already_deposited else deposit_amount
        cfg = RebalanceConfig(
            enable_ltcg_trim=enable_ltcg_trim,
            require_live_quotes=True,
            require_mon100_inav=True,
            require_depth_check=not allow_missing_depth,
        )
        plan = plan_rebalance(
            state,
            quotes,
            as_of,
            deposit_amount=effective_deposit,
            target_weights=weights,
            mon100_inav=mon100_inav,
            config=cfg,
        )
        if plan.warnings:
            plan = replace(
                plan,
                warnings=tuple(format_safe_error(w, secrets) for w in plan.warnings),
            )

        if not allow_missing_depth:
            missing_depth = [
                sym for sym, g in plan.guards.items() if g.block_reason == "DEPTH_UNAVAILABLE"
            ]
            if missing_depth:
                raise HandoffError(
                    "DEPTH_UNAVAILABLE",
                    f"Order-book depth unavailable for {missing_depth}; "
                    "pass --allow-missing-depth to override",
                    exit_code=2,
                    banner=banner,
                )

        mon_guard = plan.guards.get("MON100.NS")
        mon100_blocked = (
            mon_guard is not None
            and not mon_guard.allowed_to_buy
            and mon_guard.block_reason
            in {"MON100_INAV_UNAVAILABLE", "MON100_INAV_PREMIUM_EXCEEDED"}
        )
        if strict_inav and mon100_blocked:
            assert mon_guard is not None
            raise HandoffError(
                "MON100_INAV_BLOCKED",
                mon_guard.detail,
                exit_code=2,
                banner=banner,
            )

        return TicketResult(
            plan=plan,
            quotes=quotes,
            mon100_inav=mon100_inav,
            verification_banner=banner,
            mon100_blocked=mon100_blocked,
            db_path=resolved_db,
        )
    except HandoffError:
        raise
    except QuoteSourceError as exc:
        raise HandoffError(
            "QUOTE_SOURCE_BLOCKED",
            format_safe_error(exc, secrets),
            exit_code=2,
            banner=banner,
        ) from exc
    except RebalanceValidationError as exc:
        raise HandoffError(
            "TICKET_VALIDATION_FAILED",
            format_safe_error(exc, secrets),
            exit_code=1,
            banner=banner,
        ) from exc
    except Exception as exc:
        raise HandoffError(
            "TICKET_FAILED",
            format_safe_error(exc, secrets),
            exit_code=1,
            banner=banner,
        ) from exc


def run_harvest_march(
    *,
    db_path: Path | str | None,
    as_of_date: date | None = None,
    next_trading_date: date | None = None,
    external_ltcg_used: float = 0.0,
    min_ticket_value: float = 5_000.0,
    min_tax_saved: float = 50.0,
    allow_small_harvest: bool = False,
    save: bool = False,
    config_path: Path | None = None,
    allow_sibling_config: bool = True,
    providers: CliProviders | None = None,
) -> HarvestResult:
    """Remind open T+1 harvest rebuys, quote held EQUITY_112A sleeves, and plan Sec 112A."""
    deps = providers or CliProviders()
    secrets = _collect_preinit_secrets(deps, config_path, allow_sibling_config)
    effective_date = deps.today_fn() if as_of_date is None else as_of_date
    banner: str | None = None
    reminder_banner = ""

    def _combine_banner() -> str | None:
        parts = [p for p in (reminder_banner, banner or "") if p]
        return "\n".join(parts) if parts else None

    try:
        resolved_db = resolve_db_path(db_path)
        with contextlib.closing(deps.ledger_factory(resolved_db)) as ledger:
            state = ledger.get_portfolio_state()
            pending = tuple(ledger.list_harvest_plans(status="SOLD_AWAITING_REBUY"))
            reminder_banner = format_pending_harvest_reminders(pending, db_path=resolved_db)
            held_eq_symbols = sorted(
                {
                    lot.symbol
                    for lot in state.open_lots
                    if lot.tax_category == TaxCategory.EQUITY_112A and lot.remaining_shares > 0
                }
            )

            quotes: dict[str, QuoteSnapshot] = {}
            if held_eq_symbols:
                q_client = deps.quote_client_factory(config_path, allow_sibling_config)
                secrets.extend(collect_sensitive_values(deps, q_client))
                quotes = _sanitize_quotes_warnings(
                    q_client.get_all_quotes(held_eq_symbols, include_depth=False), secrets
                )
                banner = format_verification_banner(
                    quotes,
                    held_eq_symbols,
                    show_inav=False,
                    connect_diagnostic=_safe_connect_diagnostic(q_client, secrets),
                )
                for sym in held_eq_symbols:
                    snap = quotes.get(sym)
                    if (
                        snap is None
                        or snap.source != QuoteSource.ANGEL_ONE_LIVE
                        or snap.ltp is None
                    ):
                        raise HandoffError(
                            "QUOTE_SOURCE_BLOCKED",
                            f"Live ANGEL_ONE_LIVE quote required for equity harvest symbol {sym}",
                            exit_code=2,
                            banner=_combine_banner(),
                        )
            else:
                banner = (
                    "[INFO: NO HELD EQUITY_112A SHARES ELIGIBLE FOR MARCH TAX-GAIN HARVESTING]"
                )

            plan: HarvestPlan = plan_march_harvest(
                ledger,
                quotes,
                effective_date,
                external_ltcg_used=external_ltcg_used,
                min_ticket_value=min_ticket_value,
                min_tax_saved=min_tax_saved,
                allow_small_harvest=allow_small_harvest,
                require_live_quotes=True,
                next_trading_date=next_trading_date,
            )
            if plan.warnings:
                plan = replace(
                    plan,
                    warnings=tuple(format_safe_error(w, secrets) for w in plan.warnings),
                )
            saved_ids: tuple[int, ...] = ()
            if save and plan.legs:
                saved_ids = tuple(ledger.save_harvest_plan(plan))

            return HarvestResult(
                plan=plan,
                quotes=quotes,
                verification_banner=banner,
                pending_harvest_rebuys=pending,
                saved_plan_ids=saved_ids,
                db_path=resolved_db,
            )
    except HandoffError:
        raise
    except Exception as exc:
        raise HandoffError(
            "HARVEST_FAILED",
            format_safe_error(exc, secrets),
            exit_code=1,
            banner=_combine_banner(),
        ) from exc
