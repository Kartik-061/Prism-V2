"""Unit & isolated workflow tests for prism_v2.handoff_cli (Tasks 2 & 3)."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path

import pytest

from prism_v2.handoff_cli.cli import main
from prism_v2.handoff_cli.context import (
    CliProviders,
    HandoffError,
    format_safe_error,
    resolve_db_path,
)
from prism_v2.handoff_cli.formatter import format_status_report, format_verification_banner
from prism_v2.handoff_cli.service import (
    run_deposit,
    run_harvest_march,
    run_import_lots,
    run_record_fill,
    run_status,
    run_ticket,
)
from prism_v2.market_data.contracts import (
    IST,
    DepthLevel,
    INavSnapshot,
    INavSource,
    MarketDepth,
    QuoteSnapshot,
    QuoteSource,
)
from prism_v2.tax_ledger.contracts import DematLotImport, FillRequest, HarvestLeg, HarvestPlan
from prism_v2.tax_ledger.sqlite_store import SqliteTaxLedger


def _make_quote(
    symbol: str,
    ltp: float | None = 250.0,
    *,
    source: QuoteSource = QuoteSource.ANGEL_ONE_LIVE,
    spread_pct: float = 0.001,
    ask_notional: float = 100_000.0,
    with_depth: bool = True,
) -> QuoteSnapshot:
    depth: MarketDepth | None = None
    if with_depth and ltp is not None:
        half = spread_pct / 2.0
        bid = round(ltp * (1.0 - half), 4)
        ask = round(ltp * (1.0 + half), 4)
        qty = max(1, round(ask_notional / ask))
        depth = MarketDepth.from_levels([DepthLevel(bid, qty, 1)], [DepthLevel(ask, qty, 1)])
    return QuoteSnapshot(
        symbol=symbol,
        trading_symbol=symbol.replace(".NS", "-EQ"),
        token="10576",
        ltp=ltp,
        timestamp_ist=datetime(2026, 12, 26, 11, 30, tzinfo=IST),
        source=source,
        depth=depth,
    )


def test_resolve_db_path_default_and_secret_redaction(tmp_path: Path) -> None:
    default_path = resolve_db_path(None, project_root=tmp_path)
    assert default_path == tmp_path / "data" / "live" / "prism_ledger.db"
    assert resolve_db_path(":memory:") == ":memory:"

    raw_err = (
        "Angel session failed for api_key=MY_SECRET_API_KEY "
        "client=C99999 pin=4321 Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig"
    )
    redacted = format_safe_error(
        raw_err, secrets=("MY_SECRET_API_KEY", "C99999", "4321")
    )
    assert "MY_SECRET_API_KEY" not in redacted
    assert "C99999" not in redacted
    assert "4321" not in redacted
    assert "eyJhbGciOi" not in redacted
    assert "[REDACTED]" in redacted


def test_deposit_import_lots_record_fill_and_status_offline(tmp_path: Path) -> None:
    db_file = tmp_path / "cli_ledger.db"
    providers = CliProviders(today_fn=lambda: date(2027, 3, 19))

    # 1. Standalone cash deposit (< ₹5,000 roll-forward) with idempotency
    dep1 = run_deposit(
        db_path=db_file,
        tx_date=date(2026, 12, 1),
        amount=3_500.0,
        external_ref="dep-1",
        notes="roll-forward",
        providers=providers,
    )
    dep2 = run_deposit(
        db_path=db_file,
        tx_date=date(2026, 12, 1),
        amount=3_500.0,
        external_ref="dep-1",
        notes="roll-forward",
        providers=providers,
    )
    assert dep1.tx_id == dep2.tx_id
    assert dep1.cash_balance_after == pytest.approx(3_500.0)

    # 2. CSV lot import validation + atomic import
    csv_file = tmp_path / "demat.csv"
    csv_file.write_text(
        "symbol,acquired_date,shares,unit_cost,notes\n"
        "NIFTYBEES,2024-01-10,100,200.0,legacy\n"
        "MON100.NS,2026-06-01,50,180.0,recent\n",
        encoding="utf-8",
    )
    imp = run_import_lots(
        db_path=db_file,
        csv_path=csv_file,
        as_of_date=date(2027, 3, 19),
        external_ref="imp-csv-1",
        providers=providers,
    )
    assert imp.imported_count == 2

    # Bad CSV rows rejected cleanly
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text(
        "symbol,acquired_date,shares,unit_cost\nNIFTY50_TRI,2024-01-10,10,100.0\n",
        encoding="utf-8",
    )
    with pytest.raises(HandoffError):
        run_import_lots(db_path=db_file, csv_path=bad_csv, providers=providers)

    # 3. Atomic --deposit + --harvest-plan-id SELL -> T+1 BUY transition
    with SqliteTaxLedger(db_file) as ledger:
        plan_ids = ledger.save_harvest_plan(
            HarvestPlan(
                financial_year="FY2026-27",
                trigger_date=date(2027, 3, 19),
                rebuy_date=date(2027, 3, 22),
                headroom_remaining=100_000.0,
                expected_ltcg_harvested=4_000.0,
                legs=(
                    HarvestLeg(
                        "NIFTYBEES.NS", "SELL", date(2027, 3, 19), 50, 280.0, 14_000.0, 4_000.0
                    ),
                    HarvestLeg(
                        "NIFTYBEES.NS", "REBUY", date(2027, 3, 22), 50, 280.0, 14_000.0, 0.0
                    ),
                ),
                warnings=(),
            )
        )

    sell_res = run_record_fill(
        db_path=db_file,
        fill=FillRequest(
            date(2027, 3, 19),
            "NIFTYBEES.NS",
            "SELL",
            shares=50,
            fill_price=280.0,
            statutory_cost=20.0,
            external_ref="cli-harv-sell",
        ),
        deposit_amount=500.0,
        harvest_plan_id=plan_ids[0],
        providers=providers,
    )
    assert sell_res.tx_id > 0
    assert len(sell_res.realized_gains) == 1

    # Status shows open SOLD_AWAITING_REBUY reminder & LTCG/STCG breakdown
    status = run_status(
        db_path=db_file,
        financial_year="FY2026-27",
        external_ltcg_used=10_000.0,
        offline=True,
        providers=providers,
    )
    assert len(status.pending_harvest_rebuys) == 1
    assert status.ltcg_shares_by_symbol["NIFTYBEES.NS"] == 50
    assert status.stcg_shares_by_symbol["MON100.NS"] == 50
    rendered_status = format_status_report(status)
    assert "SOLD_AWAITING_REBUY" in rendered_status
    assert "NIFTYBEES.NS" in rendered_status

    # Complete Day T+1 REBUY atomically via record_fill
    buy_res = run_record_fill(
        db_path=db_file,
        fill=FillRequest(
            date(2027, 3, 22),
            "NIFTYBEES.NS",
            "BUY",
            shares=50,
            fill_price=280.0,
            statutory_cost=20.0,
            external_ref="cli-harv-buy",
        ),
        harvest_plan_id=plan_ids[0],
        providers=providers,
    )
    assert buy_res.harvest_status == "COMPLETED"


def test_verification_banner_displays_live_and_stale_statuses() -> None:
    quotes = {
        "NIFTYBEES.NS": _make_quote("NIFTYBEES.NS", 250.0, source=QuoteSource.ANGEL_ONE_LIVE),
        "MON100.NS": _make_quote("MON100.NS", 205.0, source=QuoteSource.LOCAL_FALLBACK_STALE),
    }
    inav = INavSnapshot(
        symbol="MON100.NS",
        inav=200.0,
        timestamp_ist=datetime(2026, 12, 26, 11, 30, tzinfo=IST),
        source=INavSource.MOTILAL_LIVE,
    )
    banner = format_verification_banner(
        quotes, ("NIFTYBEES.NS", "MON100.NS"), mon100_inav=inav, show_inav=True
    )
    assert "ANGEL_ONE_LIVE" in banner
    assert "LOCAL_FALLBACK_STALE" in banner
    assert "MOTILAL_LIVE" in banner
    assert "+2.50%" in banner
    assert "BLOCKED" in banner


class _FakeQuoteClient:
    def __init__(self, quotes: dict[str, QuoteSnapshot], *, fail_error: Exception | None = None):
        self._quotes = quotes
        self._fail_error = fail_error
        self.requested_calls: list[tuple[list[str] | None, bool]] = []

    def get_all_quotes(
        self,
        symbols: Sequence[str] | None = None,
        *,
        include_depth: bool = True,
    ) -> dict[str, QuoteSnapshot]:
        self.requested_calls.append((list(symbols) if symbols is not None else None, include_depth))
        if self._fail_error is not None:
            raise self._fail_error
        if symbols is None:
            return dict(self._quotes)
        return {sym: self._quotes[sym] for sym in symbols if sym in self._quotes}


class _FakeInavClient:
    def __init__(self, inav: INavSnapshot) -> None:
        self._inav = inav
        self.overrides_seen: list[float | None] = []

    def fetch_inav(self, manual_override: float | None = None) -> INavSnapshot:
        self.overrides_seen.append(manual_override)
        if manual_override is not None:
            return INavSnapshot(
                symbol="MON100.NS",
                inav=manual_override,
                timestamp_ist=datetime(2026, 12, 26, 11, 30, tzinfo=IST),
                source=INavSource.MANUAL_OVERRIDE,
            )
        return self._inav


def _full_live_quotes(with_depth: bool = True) -> dict[str, QuoteSnapshot]:
    return {
        "NIFTYBEES.NS": _make_quote("NIFTYBEES.NS", 250.0, with_depth=with_depth),
        "JUNIORBEES.NS": _make_quote("JUNIORBEES.NS", 700.0, with_depth=with_depth),
        "MON100.NS": _make_quote("MON100.NS", 200.0, with_depth=with_depth),
        "GOLDBEES.NS": _make_quote("GOLDBEES.NS", 100.0, with_depth=with_depth),
        "SILVERBEES.NS": _make_quote("SILVERBEES.NS", 120.0, with_depth=with_depth),
        "LIQUIDCASE.NS": _make_quote("LIQUIDCASE.NS", 105.0, with_depth=with_depth),
        "GILT5YBEES.NS": _make_quote("GILT5YBEES.NS", 50.0, with_depth=with_depth),
    }


def test_ticket_verification_fail_closed_inav_and_depth_gates(tmp_path: Path) -> None:
    db_file = tmp_path / "ticket.db"
    inav_ok = INavSnapshot(
        symbol="MON100.NS",
        inav=200.0,
        timestamp_ist=datetime(2026, 12, 26, 11, 30, tzinfo=IST),
        source=INavSource.MOTILAL_LIVE,
    )
    q_live = _full_live_quotes()
    providers = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(q_live),
        inav_client_factory=lambda: _FakeInavClient(inav_ok),
        today_fn=lambda: date(2026, 12, 26),
    )

    res = run_ticket(db_path=db_file, deposit_amount=20_000.0, providers=providers)
    assert "VERIFIED LIVE" in res.verification_banner
    assert [(t.symbol, t.shares) for t in res.plan.buy_tickets] == [
        ("LIQUIDCASE.NS", 95),
        ("NIFTYBEES.NS", 39),
    ]

    # --cash-already-deposited uses deposit_amount=0.0 cleanly (empty settled cash -> 0 tickets)
    res_already = run_ticket(
        db_path=db_file,
        deposit_amount=20_000.0,
        cash_already_deposited=True,
        providers=providers,
    )
    assert res_already.plan.deposit_amount == 0.0
    assert res_already.plan.buy_tickets == ()

    # Partial 1-of-6 LOCAL_FALLBACK_STALE aborts strictly with exit_code=2 + banner attached
    q_stale = dict(q_live)
    q_stale["SILVERBEES.NS"] = _make_quote(
        "SILVERBEES.NS", 120.0, source=QuoteSource.LOCAL_FALLBACK_STALE, with_depth=False
    )
    with pytest.raises(HandoffError) as exc_stale:
        run_ticket(
            db_path=db_file,
            deposit_amount=20_000.0,
            providers=CliProviders(
                quote_client_factory=lambda _c, _s: _FakeQuoteClient(q_stale),
                inav_client_factory=lambda: _FakeInavClient(inav_ok),
                today_fn=lambda: date(2026, 12, 26),
            ),
        )
    assert exc_stale.value.exit_code == 2
    assert exc_stale.value.banner is not None
    assert "LOCAL_FALLBACK_STALE" in exc_stale.value.banner

    # Missing depth exits 2 unless allow_missing_depth=True
    q_no_depth = _full_live_quotes(with_depth=False)
    no_depth_prov = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(q_no_depth),
        inav_client_factory=lambda: _FakeInavClient(inav_ok),
        today_fn=lambda: date(2026, 12, 26),
    )
    with pytest.raises(HandoffError) as exc_depth:
        run_ticket(db_path=db_file, deposit_amount=20_000.0, providers=no_depth_prov)
    assert exc_depth.value.exit_code == 2

    res_depth_ok = run_ticket(
        db_path=db_file,
        deposit_amount=20_000.0,
        allow_missing_depth=True,
        providers=no_depth_prov,
    )
    assert len(res_depth_ok.plan.buy_tickets) == 2

    # MON100 blocked (+5% premium) -> exit 0 default, exit 2 under strict_inav
    q_mon_prem = dict(q_live)
    q_mon_prem["MON100.NS"] = _make_quote("MON100.NS", 210.0)
    prem_prov = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(q_mon_prem),
        inav_client_factory=lambda: _FakeInavClient(inav_ok),
        today_fn=lambda: date(2026, 12, 26),
    )
    res_prem = run_ticket(db_path=db_file, deposit_amount=20_000.0, providers=prem_prov)
    assert res_prem.mon100_blocked is True
    with pytest.raises(HandoffError) as exc_strict:
        run_ticket(
            db_path=db_file, deposit_amount=20_000.0, strict_inav=True, providers=prem_prov
        )
    assert exc_strict.value.exit_code == 2


def test_harvest_march_scopes_equity_quotes_and_cli_argparse_roundtrip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_file = tmp_path / "march.db"
    as_of = date(2027, 3, 19)
    with SqliteTaxLedger(db_file) as ledger:
        ledger.import_demat_lots(
            [
                DematLotImport("NIFTYBEES.NS", date(2024, 1, 1), 300, 180.0),
                DematLotImport("JUNIORBEES.NS", date(2024, 6, 1), 200, 600.0),
                # Non-equity & stale MON100 must NOT be queried or block harvest-march!
                DematLotImport("MON100.NS", date(2024, 1, 1), 100, 120.0),
            ],
            as_of_date=as_of,
        )

    q_live = _full_live_quotes()
    q_live["MON100.NS"] = _make_quote(
        "MON100.NS", 200.0, source=QuoteSource.LOCAL_FALLBACK_STALE, with_depth=False
    )
    q_live["NIFTYBEES.NS"] = _make_quote("NIFTYBEES.NS", 280.0)
    fake_qc = _FakeQuoteClient(q_live)
    providers = CliProviders(
        quote_client_factory=lambda _c, _s: fake_qc,
        inav_client_factory=lambda: _FakeInavClient(
            INavSnapshot(
                "MON100.NS",
                200.0,
                datetime(2027, 3, 19, 11, 0, tzinfo=IST),
                INavSource.MOTILAL_LIVE,
            )
        ),
        today_fn=lambda: as_of,
        redact_secrets=("TOP_SECRET_KEY",),
    )

    harv = run_harvest_march(
        db_path=db_file,
        as_of_date=as_of,
        next_trading_date=date(2027, 3, 22),
        save=True,
        providers=providers,
    )
    # Only held EQUITY_112A symbols queried, with include_depth=False!
    assert fake_qc.requested_calls == [(["JUNIORBEES.NS", "NIFTYBEES.NS"], False)]
    assert len(harv.saved_plan_ids) == 2

    # Stale ticket aborts exit 2; valid live ticket prints banner + JSON cleanly
    rc_stale_tkt = main(
        ["ticket", "--db", str(db_file), "--deposit", "20000"], providers=providers
    )
    stale_out = capsys.readouterr()
    assert rc_stale_tkt == 2
    assert "LOCAL_FALLBACK_STALE" in stale_out.err

    cli_csv = tmp_path / "cli_lots.csv"
    cli_csv.write_text(
        "symbol,acquired_date,shares,unit_cost,notes\n"
        "GOLDBEES.NS,2024-02-01,400,70.0,gold\n",
        encoding="utf-8",
    )
    live_providers = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(_full_live_quotes()),
        inav_client_factory=lambda: _FakeInavClient(
            INavSnapshot(
                "MON100.NS",
                200.0,
                datetime(2027, 3, 19, 11, 0, tzinfo=IST),
                INavSource.MOTILAL_LIVE,
            )
        ),
        today_fn=lambda: as_of,
    )

    assert (
        main(
            ["import-lots", "--db", str(db_file), "--csv", str(cli_csv), "--as-of", "2027-03-19"],
            providers=live_providers,
        )
        == 0
    )
    assert "Imported 1 Demat" in capsys.readouterr().out

    assert (
        main(
            ["deposit", "--db", str(db_file), "--amount", "20000", "--date", "2027-03-19"],
            providers=live_providers,
        )
        == 0
    )
    assert "Recorded DEPOSIT" in capsys.readouterr().out

    assert main(["status", "--db", str(db_file)], providers=live_providers) == 0
    assert "PRISM-V2 PORTFOLIO STATUS" in capsys.readouterr().out

    assert (
        main(
            ["ticket", "--db", str(db_file), "--deposit", "20000"],
            providers=live_providers,
        )
        == 0
    )
    tkt_txt = capsys.readouterr().out
    assert "PROPOSED BUY TICKETS" in tkt_txt

    assert (
        main(
            [
                "record-fill",
                "--db",
                str(db_file),
                "--side",
                "BUY",
                "--symbol",
                "LIQUIDCASE.NS",
                "--shares",
                "100",
                "--price",
                "105.0",
                "--date",
                "2027-03-19",
            ],
            providers=live_providers,
        )
        == 0
    )
    assert "Recorded BUY" in capsys.readouterr().out

    assert (
        main(
            [
                "harvest-march",
                "--db",
                str(db_file),
                "--date",
                "2027-03-19",
                "--next-trading-date",
                "2027-03-22",
            ],
            providers=live_providers,
        )
        == 0
    )
    harv_txt = capsys.readouterr().out
    assert "MARCH SECTION 112A" in harv_txt

    rc = main(
        ["ticket", "--db", str(db_file), "--deposit", "20000", "--json"],
        providers=live_providers,
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["plan"]["deposit_amount"] == pytest.approx(20_000.0)

    # Error redaction on CLI stderr when provider raises with secret
    err_prov = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(
            {}, fail_error=RuntimeError("Angel login failed: key=TOP_SECRET_KEY")
        ),
        today_fn=lambda: as_of,
        redact_secrets=("TOP_SECRET_KEY",),
    )
    rc_err = main(["ticket", "--db", str(db_file)], providers=err_prov)
    captured = capsys.readouterr()
    assert rc_err == 1
    assert "TOP_SECRET_KEY" not in captured.err
    assert "[REDACTED]" in captured.err

    proc = subprocess.run(
        [sys.executable, "-m", "prism_v2.handoff_cli", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "harvest-march" in proc.stdout


def test_cli_hardening_status_drift_reminders_csv_redaction_and_bounds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    as_of = date(2027, 3, 19)
    db_file = tmp_path / "hardened_cli.db"
    inav_ok = INavSnapshot(
        symbol="MON100.NS",
        inav=200.0,
        timestamp_ist=datetime(2026, 12, 26, 11, 30, tzinfo=IST),
        source=INavSource.MOTILAL_LIVE,
    )
    q_live = _full_live_quotes()
    prov = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(q_live),
        inav_client_factory=lambda: _FakeInavClient(inav_ok),
        today_fn=lambda: as_of,
    )

    # 1. Empty harvest-march returns exit 0 cleanly without [BLOCKED] banner
    empty_harv = run_harvest_march(db_path=db_file, as_of_date=as_of, providers=prov)
    assert "BLOCKED" not in empty_harv.verification_banner

    # 2. Import UTF-8-with-BOM CSV cleanly, while rejecting overflow commas, compact dates,
    #    non-ASCII digits, and oversized/symlink CSVs
    bom_csv = tmp_path / "bom.csv"
    bom_csv.write_bytes(
        b"\xef\xbb\xbfsymbol,acquired_date,shares,unit_cost,notes\n"
        b"NIFTYBEES.NS,2024-01-10,100,200.0,ok\n"
    )
    imp = run_import_lots(
        db_path=db_file, csv_path=bom_csv, as_of_date=as_of, providers=prov
    )
    assert imp.holdings["NIFTYBEES.NS"] == 100

    for bad_row in (
        "symbol,acquired_date,shares,unit_cost\nNIFTYBEES.NS,2024-01-10,10,1,200.0\n",
        "symbol,acquired_date,shares,unit_cost\nNIFTYBEES.NS,20240110,10,200.0\n",
        "symbol,acquired_date,shares,unit_cost\nNIFTYBEES.NS,2024-01-10,\u0967\u0966,200.0\n",
    ):
        bad_csv = tmp_path / "bad.csv"
        bad_csv.write_text(bad_row, encoding="utf-8")
        with pytest.raises(HandoffError) as exc_csv:
            run_import_lots(
                db_path=db_file, csv_path=bad_csv, as_of_date=as_of, providers=prov
            )
        assert exc_csv.value.code == "CSV_INVALID"

    # 3. status (offline=False) renders live weights, target weights, drift, and source tag;
    #    stale quote MUST NOT appear under unannotated Live LTP header without warning/tag
    stat_live = run_status(db_path=db_file, offline=False, providers=prov)
    stat_txt = format_status_report(stat_live)
    assert "Weight" in stat_txt and "Drift" in stat_txt
    assert "ANGEL_ONE_LIVE" in stat_txt

    q_with_stale = dict(q_live)
    q_with_stale["NIFTYBEES.NS"] = _make_quote(
        "NIFTYBEES.NS", 250.0, source=QuoteSource.LOCAL_FALLBACK_STALE, with_depth=False
    )
    stat_stale_prov = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(q_with_stale),
        inav_client_factory=lambda: _FakeInavClient(inav_ok),
        today_fn=lambda: as_of,
    )
    stat_stale = run_status(db_path=db_file, offline=False, providers=stat_stale_prov)
    stale_txt = format_status_report(stat_stale)
    assert "LOCAL_FALLBACK_STALE" in stale_txt

    # 4. ticket: MON100 missing depth + bad iNAV still exits 2 DEPTH_UNAVAILABLE;
    #    missing quote symbol key exits 2 QUOTE_SOURCE_BLOCKED; negative deposit rejected even
    #    with --cash-already-deposited
    q_mon_no_depth = dict(q_live)
    q_mon_no_depth["MON100.NS"] = _make_quote("MON100.NS", 250.0, with_depth=False)
    mon_prov = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(q_mon_no_depth),
        inav_client_factory=lambda: _FakeInavClient(
            INavSnapshot("MON100.NS", None, None, INavSource.UNAVAILABLE, "blocked")
        ),
        today_fn=lambda: as_of,
    )
    with pytest.raises(HandoffError) as exc_depth:
        run_ticket(db_path=db_file, deposit_amount=20_000.0, providers=mon_prov)
    assert exc_depth.value.exit_code == 2
    assert exc_depth.value.code == "DEPTH_UNAVAILABLE"

    q_missing = dict(q_live)
    del q_missing["GOLDBEES.NS"]
    miss_prov = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(q_missing),
        inav_client_factory=lambda: _FakeInavClient(inav_ok),
        today_fn=lambda: as_of,
    )
    with pytest.raises(HandoffError) as exc_miss:
        run_ticket(db_path=db_file, deposit_amount=20_000.0, providers=miss_prov)
    assert exc_miss.value.exit_code == 2

    with pytest.raises(HandoffError):
        run_ticket(
            db_path=db_file,
            deposit_amount=-100.0,
            cash_already_deposited=True,
            providers=prov,
        )

    # 5. harvest-march preserves SOLD_AWAITING_REBUY reminder when quote fetch fails!
    with SqliteTaxLedger(db_file) as ledger:
        pids = ledger.save_harvest_plan(
            HarvestPlan(
                financial_year="FY2026-27",
                trigger_date=as_of,
                rebuy_date=date(2027, 3, 22),
                headroom_remaining=100_000.0,
                expected_ltcg_harvested=5_000.0,
                legs=(
                    HarvestLeg(
                        "NIFTYBEES.NS", "SELL", as_of, 100, 250.0, 25_000.0, 5_000.0
                    ),
                    HarvestLeg(
                        "NIFTYBEES.NS", "REBUY", date(2027, 3, 22), 100, 250.0, 25_000.0, 0.0
                    ),
                ),
                warnings=(),
            )
        )
    sell_fill = run_record_fill(
        db_path=db_file,
        fill=FillRequest(as_of, "niftybees", "SELL", shares=100, fill_price=250.0),
        harvest_plan_id=pids[0],
        providers=prov,
    )
    assert sell_fill.symbol == "NIFTYBEES.NS"

    # Unmarked same-day BUY while SOLD_AWAITING_REBUY is active today emits warning
    same_day_warn_fill = run_record_fill(
        db_path=db_file,
        fill=FillRequest(as_of, "NIFTYBEES.NS", "BUY", shares=1, fill_price=250.0),
        providers=prov,
    )
    assert any("intraday netting" in w.lower() for w in same_day_warn_fill.warnings)

    down_prov = CliProviders(
        quote_client_factory=lambda _c, _s: _FakeQuoteClient(
            {}, fail_error=RuntimeError("broker down")
        ),
        today_fn=lambda: as_of,
    )
    with pytest.raises(HandoffError) as exc_harv_err:
        run_harvest_march(db_path=db_file, as_of_date=as_of, providers=down_prov)
    assert exc_harv_err.value.banner is not None
    assert "SOLD_AWAITING_REBUY" in exc_harv_err.value.banner

    # 6. Pre-init JSON file secret redaction + expanded patterns + ValueError redaction + NaN JSON
    cred_file = tmp_path / "secret_broker.json"
    cred_file.write_text(
        json.dumps(
            {
                "API_KEY": "FILE_INIT_API_SECRET",
                "CLIENT_CODE": "FCL999",
                "PIN": "9876",
                "TOTP_KEY": "JBSWY3DPEHPK3PXP",
            }
        ),
        encoding="utf-8",
    )

    def _boom_factory(_c: Path | None, _s: bool) -> _FakeQuoteClient:
        raise RuntimeError("Init failed FILE_INIT_API_SECRET pin=9876")

    init_err_prov = CliProviders(quote_client_factory=_boom_factory, today_fn=lambda: as_of)
    with pytest.raises(HandoffError) as exc_init:
        run_ticket(
            db_path=db_file,
            config_path=cred_file,
            allow_sibling_config=False,
            providers=init_err_prov,
        )
    assert "FILE_INIT_API_SECRET" not in exc_init.value.message
    assert "9876" not in exc_init.value.message

    msg = format_safe_error(
        "Headers={'X-PrivateKey': 'PRIV_VAL', 'refreshToken': 'REF_VAL'} "
        "totp_secret=TOTP_EQ client_code=CC_EQ Bearer abc+def/ghi= "
        "eyJhbGciOiJIUzI1.eyJzdWIiOiIxIn0.sig_trailing-"
    )
    for leaked in ("PRIV_VAL", "REF_VAL", "TOTP_EQ", "CC_EQ", "abc+def/ghi=", "sig_trailing-"):
        assert leaked not in msg

    # run_status catches sqlite3/runtime errors & cli catches ValueError cleanly via redaction
    bad_db = tmp_path / "not_a_db_dir"
    bad_db.mkdir()
    assert main(["status", "--db", str(bad_db), "--offline"], providers=prov) == 1
    assert "Traceback" not in capsys.readouterr().err

    from prism_v2.handoff_cli.formatter import format_result_json

    with pytest.raises(ValueError):
        format_result_json({"bad": float("nan")})


def test_handoff_cli_surfaces_redacted_connect_diagnostic_without_secrets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_file = tmp_path / "diag.db"
    totp_val = "JBSWY3DPEHPK3PXP"

    class DiagQuoteClient:
        credentials = type(
            "FakeCreds",
            (),
            {
                "api_key": "DIAG_SECRET_KEY",
                "client_code": "DIAG_CLIENT",
                "pin": "0456",
                "totp_key": totp_val,
            },
        )()
        last_connect_error = (
            "SmartAPI auth rejected DIAG_SECRET_KEY pin=0456 Bearer hdr.pay.sig"
        )

        def get_all_quotes(
            self,
            symbols: Sequence[str] | None = None,
            *,
            include_depth: bool = True,
        ) -> dict[str, QuoteSnapshot]:
            syms = symbols or ("NIFTYBEES.NS",)
            return {
                sym: _make_quote(sym, None, source=QuoteSource.UNAVAILABLE, with_depth=False)
                for sym in syms
            }

    diag_prov = CliProviders(
        quote_client_factory=lambda _c, _s: DiagQuoteClient(),
        inav_client_factory=lambda: _FakeInavClient(
            INavSnapshot("MON100.NS", None, None, INavSource.UNAVAILABLE, error="offline")
        ),
        today_fn=lambda: date(2026, 12, 28),
    )

    stat_res = run_status(db_path=db_file, providers=diag_prov)
    assert stat_res.verification_banner is not None
    assert "DIAGNOSTIC" in stat_res.verification_banner
    assert "SmartAPI auth rejected" in stat_res.verification_banner
    for sec in ("DIAG_SECRET_KEY", "0456", "hdr.pay.sig"):
        assert sec not in stat_res.verification_banner

    with pytest.raises(HandoffError) as exc_tkt:
        run_ticket(db_path=db_file, providers=diag_prov)
    assert exc_tkt.value.exit_code == 2
    assert exc_tkt.value.banner is not None
    assert "DIAGNOSTIC" in exc_tkt.value.banner
    assert "SmartAPI auth rejected" in exc_tkt.value.banner
    for sec in ("DIAG_SECRET_KEY", "0456", "hdr.pay.sig"):
        assert sec not in exc_tkt.value.banner
        assert sec not in exc_tkt.value.message

    # Quote-fetch runtime diagnostic (last_quote_error when connect succeeded) also surfaces
    class QuoteErrClient:
        credentials = DiagQuoteClient.credentials
        last_connect_error = None
        last_quote_error = "AB1004: Rate limit hit for DIAG_SECRET_KEY"

        def get_all_quotes(
            self,
            symbols: Sequence[str] | None = None,
            *,
            include_depth: bool = True,
        ) -> dict[str, QuoteSnapshot]:
            syms = symbols or ("NIFTYBEES.NS",)
            return {
                sym: _make_quote(sym, None, source=QuoteSource.UNAVAILABLE, with_depth=False)
                for sym in syms
            }

    qerr_prov = CliProviders(
        quote_client_factory=lambda _c, _s: QuoteErrClient(),
        inav_client_factory=lambda: _FakeInavClient(
            INavSnapshot("MON100.NS", None, None, INavSource.UNAVAILABLE, error="offline")
        ),
        today_fn=lambda: date(2026, 12, 28),
    )
    qerr_stat = run_status(db_path=db_file, providers=qerr_prov)
    assert qerr_stat.verification_banner is not None
    assert "AB1004: Rate limit hit" in qerr_stat.verification_banner
    assert "DIAG_SECRET_KEY" not in qerr_stat.verification_banner

    # Omni-Terminal pre-init secret redaction matches AngelOneQuoteClient._SIBLING_REPOS
    from prism_v2.handoff_cli.context import extract_config_file_secrets

    codex_dir = tmp_path / "CODEX"
    prism_root = codex_dir / "Prism-V2"
    omni_cfg = codex_dir / "Omni-Terminal" / "config" / "broker_angel_one.json"
    prism_root.mkdir(parents=True)
    omni_cfg.parent.mkdir(parents=True)
    omni_cfg.write_text(
        json.dumps(
            {
                "API_KEY": "OMNI_SECRET_99",
                "CLIENT_CODE": "OMNI1",
                "PIN": 888,
                "TOTP_KEY": "JBSWY3DPEHPK3PXP",
                "broker": "Angel",
                "notes": "live",
            }
        ),
        encoding="utf-8",
    )
    extracted = extract_config_file_secrets(None, True, project_root=prism_root)
    assert "OMNI_SECRET_99" in extracted
    assert "888" in extracted
    assert "Angel" not in extracted
    assert "live" not in extracted

    # --json output redacts sensitive QuoteSnapshot.warning / diagnostic values cleanly
    class LeakyWarningQuoteClient:
        credentials = DiagQuoteClient.credentials
        last_connect_error = None
        last_quote_error = None

        def get_all_quotes(
            self,
            symbols: Sequence[str] | None = None,
            *,
            include_depth: bool = True,
        ) -> dict[str, QuoteSnapshot]:
            syms = symbols or ("NIFTYBEES.NS",)
            return {
                sym: QuoteSnapshot(
                    symbol=sym,
                    trading_symbol=sym.replace(".NS", "-EQ"),
                    token="10576",
                    ltp=None,
                    timestamp_ist=datetime(2026, 12, 28, 10, 0, tzinfo=IST),
                    source=QuoteSource.UNAVAILABLE,
                    depth=None,
                    warning="Failed DIAG_SECRET_KEY pin=0456 Bearer raw_jwt_abc",
                )
                for sym in syms
            }

    leaky_prov = CliProviders(
        quote_client_factory=lambda _c, _s: LeakyWarningQuoteClient(),
        today_fn=lambda: date(2026, 12, 28),
    )
    capsys.readouterr()
    rc = main(["status", "--db", str(db_file), "--json"], providers=leaky_prov)
    assert rc == 0
    json_out = capsys.readouterr().out
    assert "DIAG_SECRET_KEY" not in json_out
    assert "0456" not in json_out
    assert "raw_jwt_abc" not in json_out

    # Test filesystem isolation: run_status/run_ticket with mocked provider never read host configs
    assert (
        run_status(db_path=db_file, offline=True, providers=leaky_prov).as_of_date
        == date(2026, 12, 28)
    )
    fake_host_cfg = extract_config_file_secrets(None, True, project_root=tmp_path)
    assert fake_host_cfg == ()

    # Custom --db propagates into pending SOLD_AWAITING_REBUY reminder command,
    # --config/--no-sibling-config flags work, and JSON output redacts file secrets
    from prism_v2.handoff_cli.formatter import format_pending_harvest_reminders

    rem_custom = format_pending_harvest_reminders(
        [
            {
                "id": 7,
                "symbol": "NIFTYBEES.NS",
                "shares": 25,
                "limit_price": 287.0,
                "rebuy_date": "2027-03-19",
                "status": "SOLD_AWAITING_REBUY",
            }
        ],
        db_path=db_file,
    )
    assert f'--db "{db_file}"' in rem_custom

    cfg_secret_file = tmp_path / "cli_broker.json"
    cfg_secret_file.write_text(
        json.dumps(
            {
                "API_KEY": "CLI_FILE_SECRET_888",
                "CLIENT_CODE": "C_FILE_1",
                "PIN": "0789",
                "TOTP_KEY": totp_val,
            }
        ),
        encoding="utf-8",
    )

    class LeakyInavClient:
        def fetch_inav(self, manual_override: float | None = None) -> INavSnapshot:
            return INavSnapshot(
                symbol="MON100.NS",
                inav=None,
                timestamp_ist=None,
                source=INavSource.UNAVAILABLE,
                error="iNAV error carrying CLI_FILE_SECRET_888 pin=0789",
            )

    live_quotes = {
        sym: _make_quote(sym, 150.0, source=QuoteSource.ANGEL_ONE_LIVE)
        for sym in (
            "NIFTYBEES.NS",
            "JUNIORBEES.NS",
            "MON100.NS",
            "GOLDBEES.NS",
            "SILVERBEES.NS",
            "LIQUIDCASE.NS",
        )
    }
    seen_cfg: list[tuple[Path | None, bool]] = []

    class CaptureQuoteClient:
        def get_all_quotes(
            self,
            symbols: Sequence[str] | None = None,
            *,
            include_depth: bool = True,
        ) -> dict[str, QuoteSnapshot]:
            return live_quotes

    def _capture_factory(cfg_p: Path | None, sib: bool) -> CaptureQuoteClient:
        seen_cfg.append((cfg_p, sib))
        return CaptureQuoteClient()

    cfg_prov = CliProviders(
        quote_client_factory=_capture_factory,
        inav_client_factory=LeakyInavClient,
        today_fn=lambda: date(2026, 12, 28),
    )
    capsys.readouterr()
    rc_tkt = main(
        [
            "ticket",
            "--db",
            str(db_file),
            "--config",
            str(cfg_secret_file),
            "--no-sibling-config",
            "--json",
        ],
        providers=cfg_prov,
    )
    assert rc_tkt == 0
    assert seen_cfg[-1] == (cfg_secret_file, False)
    tkt_json = capsys.readouterr().out
    assert "CLI_FILE_SECRET_888" not in tkt_json
    assert "0789" not in tkt_json

