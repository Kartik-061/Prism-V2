"""Tests for SqliteTaxLedger lifecycle, deposits, BUY lots, and idempotency (Task 2)."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import cast

import pytest

from prism_v2.market_data.contracts import IST, TaxCategory
from prism_v2.tax_ledger.contracts import (
    ChronologicalOrderError,
    DematLotImport,
    FillRequest,
    IdempotencyConflictError,
    InsufficientCashError,
    InsufficientHoldingsError,
    TaxPolicy,
    TaxValidationError,
)
from prism_v2.tax_ledger.sqlite_store import SqliteTaxLedger
from prism_v2.tax_ledger.tax_rules import compute_fy_tax_summary


def test_ledger_pragmas_and_context_manager(tmp_path: Path) -> None:
    with SqliteTaxLedger(":memory:") as mem_ledger:
        mode = mem_ledger.connection.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = mem_ledger.connection.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(mode).lower() == "memory"
        assert fk == 1

    db_file = tmp_path / "nested" / "ledger.db"
    with SqliteTaxLedger(db_file) as file_ledger:
        mode = file_ledger.connection.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = file_ledger.connection.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert fk == 1

    with pytest.raises(sqlite3.ProgrammingError):
        file_ledger.connection.execute("SELECT 1")


def test_cash_deposit_validation_and_idempotency(tmp_path: Path) -> None:
    with SqliteTaxLedger(tmp_path / "ledger.db") as ledger:
        tx1 = ledger.record_cash_deposit(date(2026, 4, 1), 20_000.0, external_ref="dep-2026-04")
        tx2 = ledger.record_cash_deposit(date(2026, 4, 1), 20_000.0000, external_ref="dep-2026-04")
        assert tx1 == tx2
        assert ledger.get_portfolio_state().cash_balance == pytest.approx(20_000.0)

        with pytest.raises(IdempotencyConflictError):
            ledger.record_cash_deposit(date(2026, 4, 1), 25_000.0, external_ref="dep-2026-04")
        assert ledger.get_portfolio_state().cash_balance == pytest.approx(20_000.0)

        for bad_amt in (0.0, -500.0, float("nan"), float("inf")):
            with pytest.raises(TaxValidationError):
                ledger.record_cash_deposit(date(2026, 4, 2), bad_amt)


def test_buy_fill_creates_fifo_lot_checks_cash_and_canonicalizes_idempotency(
    tmp_path: Path,
) -> None:
    with SqliteTaxLedger(tmp_path / "ledger.db") as ledger:
        ledger.record_cash_deposit(date(2026, 4, 5), 10_000.0)

        with pytest.raises(InsufficientCashError):
            ledger.record_fill(
                FillRequest(
                    trade_date=date(2026, 4, 5),
                    symbol="NIFTYBEES",
                    side="BUY",
                    shares=50,
                    fill_price=250.0,
                )
            )
        assert ledger.get_portfolio_state().cash_balance == pytest.approx(10_000.0)

        # Buy 20 NIFTYBEES @ 250 + 50 statutory -> cost basis 252.50/sh, outlay 5,050
        res1 = ledger.record_fill(
            FillRequest(
                trade_date=date(2026, 4, 5),
                symbol="niftybees",
                side="BUY",
                shares=20,
                fill_price=250.0,
                statutory_cost=50.0,
                external_ref="buy-001",
            )
        )
        # Canonical symbol alias 'NIFTYBEES-EQ' + same numeric values must replay cleanly
        res2 = ledger.record_fill(
            FillRequest(
                trade_date=date(2026, 4, 5),
                symbol="NIFTYBEES-EQ",
                side="BUY",
                shares=20,
                fill_price=250.000,
                statutory_cost=50.00,
                external_ref="buy-001",
            )
        )
        assert res1 == []
        assert res2 == []

        state = ledger.get_portfolio_state()
        assert state.cash_balance == pytest.approx(4_950.0)
        assert state.holdings == {"NIFTYBEES.NS": 20}
        assert len(state.open_lots) == 1
        assert state.open_lots[0].unit_cost == pytest.approx(252.50)
        assert state.open_lots[0].tax_category == TaxCategory.EQUITY_112A

        with pytest.raises(IdempotencyConflictError):
            ledger.record_fill(
                FillRequest(
                    trade_date=date(2026, 4, 5),
                    symbol="NIFTYBEES.NS",
                    side="BUY",
                    shares=21,
                    fill_price=250.0,
                    statutory_cost=50.0,
                    external_ref="buy-001",
                )
            )


def test_fifo_sell_multi_lot_prorates_statutory_cost_and_replays_idempotently(
    tmp_path: Path,
) -> None:
    with SqliteTaxLedger(tmp_path / "fifo.db") as ledger:
        ledger.record_cash_deposit(date(2025, 1, 1), 50_000.0)
        # Lot 1: 10 shares on 2025-02-01 @ 200.0 (unit_cost=200.0)
        ledger.record_fill(
            FillRequest(date(2025, 2, 1), "NIFTYBEES", "BUY", shares=10, fill_price=200.0)
        )
        # Lot 2: 10 shares on 2026-01-10 @ 240.0 (unit_cost=240.0)
        ledger.record_fill(
            FillRequest(date(2026, 1, 10), "NIFTYBEES", "BUY", shares=10, fill_price=240.0)
        )

        # Excessive statutory cost rejected cleanly
        with pytest.raises(TaxValidationError):
            ledger.record_fill(
                FillRequest(
                    date(2026, 5, 1),
                    "NIFTYBEES",
                    "SELL",
                    shares=5,
                    fill_price=260.0,
                    statutory_cost=2000.0,
                )
            )

        # Chronological SELL before Lot 1 acquired_date rejected cleanly and rolls back
        with pytest.raises(ChronologicalOrderError):
            ledger.record_fill(
                FillRequest(date(2025, 1, 15), "NIFTYBEES", "SELL", shares=5, fill_price=210.0)
            )
        assert ledger.get_holdings() == {"NIFTYBEES.NS": 20}

        # Overselling rejected atomically
        with pytest.raises(InsufficientHoldingsError):
            ledger.record_fill(
                FillRequest(date(2026, 5, 1), "NIFTYBEES", "SELL", shares=25, fill_price=260.0)
            )
        assert ledger.get_holdings() == {"NIFTYBEES.NS": 20}

        # Sell 15 shares on 2026-05-01 @ 260.0 with statutory_cost=30.0 (₹2/sh net deduction)
        # sell_unit_net_price = (15 * 260 - 30) / 15 = 258.0 across BOTH lots
        sell_req = FillRequest(
            trade_date=date(2026, 5, 1),
            symbol="NIFTYBEES.NS",
            side="SELL",
            shares=15,
            fill_price=260.0,
            statutory_cost=30.0,
            external_ref="sell-001",
        )
        gains1 = ledger.record_fill(sell_req)
        gains2 = ledger.record_fill(
            FillRequest(
                trade_date=date(2026, 5, 1),
                symbol="niftybees",
                side="SELL",
                shares=15,
                fill_price=260.0,
                statutory_cost=30.0,
                external_ref="sell-001",
            )
        )
        assert gains1 == gains2
        assert len(gains1) == 2

        # Lot 1 (10 shares, >1y LTCG): (258 - 200) * 10 = 580.0
        assert gains1[0].shares_sold == 10
        assert gains1[0].sell_unit_net_price == pytest.approx(258.0)
        assert gains1[0].gross_gain == pytest.approx(580.0)
        assert gains1[0].is_long_term is True

        # Lot 2 (5 shares, <=1y STCG): (258 - 240) * 5 = 90.0
        assert gains1[1].shares_sold == 5
        assert gains1[1].sell_unit_net_price == pytest.approx(258.0)
        assert gains1[1].gross_gain == pytest.approx(90.0)
        assert gains1[1].is_long_term is False

        assert ledger.get_holdings() == {"NIFTYBEES.NS": 5}
        eligible = ledger.get_eligible_ltcg_lots("NIFTYBEES", date(2026, 5, 1))
        assert eligible == ()

        fy = ledger.summarize_fy_taxes("FY2026-27")
        assert fy.raw_eq_112a_ltcg == pytest.approx(580.0)
        assert fy.raw_eq_112a_stcg == pytest.approx(90.0)
        assert fy.total_tax == pytest.approx(90.0 * 0.20 * 1.04)


def test_import_demat_lots_atomic_and_idempotent(tmp_path: Path) -> None:
    with SqliteTaxLedger(tmp_path / "import.db") as ledger:
        ledger.record_cash_deposit(date(2026, 4, 1), 1_000.0)
        lots = [
            DematLotImport("niftybees", date(2024, 2, 29), 10, 210.0, "seed"),
            DematLotImport("MON100-EQ", date(2024, 6, 1), 25, 145.0, "seed"),
        ]
        n1 = ledger.import_demat_lots(
            lots, external_ref="imp-1", as_of_date=date(2026, 4, 1)
        )
        n2 = ledger.import_demat_lots(
            lots, external_ref="imp-1", as_of_date=date(2026, 4, 1)
        )
        assert n1 == 2
        assert n2 == 2
        state = ledger.get_portfolio_state()
        assert state.cash_balance == pytest.approx(1_000.0)
        assert state.holdings == {"MON100.NS": 25, "NIFTYBEES.NS": 10}

        with pytest.raises(IdempotencyConflictError):
            ledger.import_demat_lots(
                [DematLotImport("NIFTYBEES.NS", date(2024, 2, 29), 11, 210.0)],
                external_ref="imp-1",
                as_of_date=date(2026, 4, 1),
            )

        with pytest.raises(TaxValidationError):
            ledger.import_demat_lots(
                [DematLotImport("NIFTYBEES.NS", date(2026, 5, 1), 5, 200.0)],
                as_of_date=date(2026, 4, 1),
            )


def test_ledger_hardening_chronology_none_debt_immutability_and_idempotency(
    tmp_path: Path,
) -> None:
    from datetime import datetime
    from typing import Any, cast

    from prism_v2.tax_ledger.contracts import ChronologicalOrderError

    with pytest.raises(TaxValidationError):
        SqliteTaxLedger("")

    with SqliteTaxLedger(tmp_path / "hardened.db") as ledger:
        busy_ms = ledger.connection.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert int(busy_ms) >= 5000

        # Empty Demat import rejected; benchmark TaxCategory.NONE rejected
        with pytest.raises(TaxValidationError):
            ledger.import_demat_lots([])
        with pytest.raises(TaxValidationError):
            ledger.import_demat_lots([DematLotImport("NIFTY50_TRI", date(2024, 1, 1), 10, 100.0)])

        # PortfolioState mappings must be immutable MappingProxyType
        state = ledger.get_portfolio_state()
        with pytest.raises(TypeError):
            cast(dict[str, Any], state.holdings)["X"] = 1
        with pytest.raises(TypeError):
            cast(dict[str, Any], state.fy_realized_eq_ltcg)["FY2026-27"] = 1.0

        # DEBT_50AA held >12m must NOT appear in get_eligible_ltcg_lots
        ledger.import_demat_lots(
            [DematLotImport("LIQUIDCASE.NS", date(2024, 1, 1), 20, 100.0)],
            external_ref="imp-1",
            as_of_date=date(2026, 6, 1),
        )
        assert ledger.get_eligible_ltcg_lots("LIQUIDCASE.NS", date(2026, 6, 1)) == ()

        # Deposit with synthetic "imp-1::item-0" external_ref must succeed cleanly
        dep_id = ledger.record_cash_deposit(
            date(2026, 6, 1),
            100.0,
            external_ref="  imp-1::item-0  ",
            notes="seed",
        )
        assert dep_id > 0

        # Sub-5e-11 difference caught by repr(float) in payload_hash; stripped ref replays cleanly
        assert (
            ledger.record_cash_deposit(
                date(2026, 6, 1), 100.0, external_ref="imp-1::item-0", notes="seed"
            )
            == dep_id
        )
        with pytest.raises(IdempotencyConflictError):
            ledger.record_cash_deposit(
                date(2026, 6, 1),
                100.0 + 1e-11,
                external_ref="imp-1::item-0",
                notes="seed",
            )
        with pytest.raises(IdempotencyConflictError):
            ledger.record_cash_deposit(
                date(2026, 6, 1), 100.0, external_ref="imp-1::item-0", notes="changed"
            )

        # Negative cash not allowed even by 1e-10 when allow_negative_cash=False
        with pytest.raises(InsufficientCashError):
            ledger.record_fill(
                FillRequest(
                    date(2026, 6, 1),
                    "NIFTYBEES.NS",
                    "BUY",
                    shares=1,
                    fill_price=100.0 + 1e-10,
                )
            )

        # Benchmark fill and datetime masquerading as date rejected
        with pytest.raises(TaxValidationError):
            ledger.record_fill(
                FillRequest(date(2026, 6, 1), "NIFTY50_TRI", "BUY", shares=1, fill_price=50.0)
            )
        with pytest.raises(TaxValidationError):
            ledger.record_cash_deposit(datetime(2026, 6, 1, 10, 0), 50.0)

        # Backdated BUY or import before an existing SELL date must raise ChronologicalOrderError
        ledger.record_fill(
            FillRequest(date(2026, 6, 1), "NIFTYBEES.NS", "BUY", shares=1, fill_price=100.0)
        )
        ledger.record_fill(
            FillRequest(date(2026, 6, 10), "NIFTYBEES.NS", "SELL", shares=1, fill_price=110.0)
        )
        with pytest.raises(ChronologicalOrderError):
            ledger.record_fill(
                FillRequest(date(2026, 6, 5), "NIFTYBEES.NS", "BUY", shares=1, fill_price=90.0),
                allow_negative_cash=True,
            )
        with pytest.raises(ChronologicalOrderError):
            ledger.import_demat_lots(
                [DematLotImport("NIFTYBEES.NS", date(2026, 6, 5), 5, 90.0)],
                as_of_date=date(2026, 6, 15),
            )


def test_record_fill_atomic_composite_idempotency_rollback_and_tax_payment(
    tmp_path: Path,
) -> None:
    from prism_v2.tax_ledger.contracts import HarvestLeg, HarvestPlan

    with SqliteTaxLedger(tmp_path / "atomic_cli.db") as ledger:
        ledger.import_demat_lots(
            [DematLotImport("NIFTYBEES.NS", date(2024, 1, 1), 100, 180.0)],
            as_of_date=date(2027, 3, 19),
        )
        plan = HarvestPlan(
            financial_year="FY2026-27",
            trigger_date=date(2027, 3, 19),
            rebuy_date=date(2027, 3, 22),
            headroom_remaining=100_000.0,
            expected_ltcg_harvested=10_000.0,
            legs=(
                HarvestLeg("NIFTYBEES.NS", "SELL", date(2027, 3, 19), 50, 280.0, 14_000.0, 5_000.0),
                HarvestLeg("NIFTYBEES.NS", "REBUY", date(2027, 3, 22), 50, 280.0, 14_000.0, 0.0),
            ),
            warnings=(),
        )
        plan_ids = ledger.save_harvest_plan(plan)

        # Atomic deposit + SELL + harvest SOLD transition -> composite idempotency replay
        tx_sell_1, gains_1 = ledger.record_fill_atomic(
            FillRequest(
                date(2027, 3, 19),
                "NIFTYBEES.NS",
                "SELL",
                shares=50,
                fill_price=280.0,
                statutory_cost=20.0,
                external_ref="atomic-sell-1",
            ),
            deposit_amount=500.0,
            harvest_plan_id=plan_ids[0],
        )
        tx_sell_2, gains_2 = ledger.record_fill_atomic(
            FillRequest(
                date(2027, 3, 19),
                "NIFTYBEES.NS",
                "SELL",
                shares=50,
                fill_price=280.0,
                statutory_cost=20.0,
                external_ref="atomic-sell-1",
            ),
            deposit_amount=500.0,
            harvest_plan_id=plan_ids[0],
        )
        assert tx_sell_1 == tx_sell_2
        assert gains_1 == gains_2
        assert len(gains_1) == 1
        assert ledger.list_harvest_plans(status="SOLD_AWAITING_REBUY")[0]["sell_tx_id"] == tx_sell_1
        assert ledger.get_portfolio_state().cash_balance == pytest.approx(14_480.0)
        # Single composite idempotency key entry stores atomic result cleanly
        idem_count = ledger.connection.execute(
            "SELECT COUNT(*) AS cnt FROM idempotency_keys"
        ).fetchone()["cnt"]
        assert idem_count == 1

        # Rollback check: same-day REBUY attempt with deposit rolls back BOTH deposit + BUY
        cash_before_bad = ledger.get_portfolio_state().cash_balance
        with pytest.raises(TaxValidationError, match="after"):
            ledger.record_fill_atomic(
                FillRequest(
                    date(2027, 3, 19),
                    "NIFTYBEES.NS",
                    "BUY",
                    shares=50,
                    fill_price=280.0,
                    external_ref="atomic-bad-rebuy",
                ),
                deposit_amount=1_000.0,
                harvest_plan_id=plan_ids[0],
            )
        assert ledger.get_portfolio_state().cash_balance == pytest.approx(cash_before_bad)
        assert ledger.get_holdings()["NIFTYBEES.NS"] == 50

        # Valid T+1 REBUY with extra deposit transitions cleanly to COMPLETED
        tx_buy, buy_gains = ledger.record_fill_atomic(
            FillRequest(
                date(2027, 3, 22),
                "NIFTYBEES.NS",
                "BUY",
                shares=50,
                fill_price=280.0,
                statutory_cost=20.0,
                external_ref="atomic-buy-1",
            ),
            deposit_amount=200.0,
            harvest_plan_id=plan_ids[0],
        )
        assert buy_gains == []
        assert ledger.list_harvest_plans(status="COMPLETED")[0]["rebuy_tx_id"] == tx_buy

        # record_tax_payment validates 0 < amount <= cash_balance + idempotency
        cash_pre_tax = ledger.get_portfolio_state().cash_balance
        with pytest.raises(TaxValidationError):
            ledger.record_tax_payment(date(2027, 3, 31), 0.0)
        with pytest.raises(InsufficientCashError):
            ledger.record_tax_payment(date(2027, 3, 31), cash_pre_tax + 1.0)
        tax_tx1 = ledger.record_tax_payment(
            date(2027, 3, 31), 150.0, external_ref="fy-tax-2027"
        )
        tax_tx2 = ledger.record_tax_payment(
            date(2027, 3, 31), 150.0, external_ref="fy-tax-2027"
        )
        assert tax_tx1 == tax_tx2
        assert ledger.get_portfolio_state().cash_balance == pytest.approx(cash_pre_tax - 150.0)


def test_sqlite_overflow_idempotency_ist_default_and_harvest_uniqueness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prism_v2.tax_ledger.contracts import HarvestLeg, HarvestPlan

    with SqliteTaxLedger(tmp_path / "hardened.db") as ledger:
        # Int64 ceiling & excessive monetary bounds rejected cleanly (no OverflowError/Inf)
        with pytest.raises(TaxValidationError):
            ledger.record_cash_deposit(date(2025, 1, 2), 1e15)
        with pytest.raises(TaxValidationError):
            ledger.record_fill(
                FillRequest(
                    date(2025, 1, 2), "NIFTYBEES.NS", "BUY", shares=2**63, fill_price=10.0
                ),
                allow_negative_cash=True,
            )

        # allow_negative_cash participates in idempotency payload_hash
        ledger.record_fill(
            FillRequest(
                date(2025, 1, 2),
                "NIFTYBEES.NS",
                "BUY",
                shares=1,
                fill_price=100.0,
                external_ref="allow-neg-idem",
            ),
            allow_negative_cash=True,
        )
        with pytest.raises(IdempotencyConflictError):
            ledger.record_fill(
                FillRequest(
                    date(2025, 1, 2),
                    "NIFTYBEES.NS",
                    "BUY",
                    shares=1,
                    fill_price=100.0,
                    external_ref="allow-neg-idem",
                ),
                allow_negative_cash=False,
            )

        # Default import_demat_lots as_of_date uses IST today cleanly across midnight UTC
        import prism_v2.tax_ledger.sqlite_store as store_mod

        class _FakeIstNow:
            @classmethod
            def now(cls, tz: object = None) -> datetime:
                return datetime(2026, 4, 1, 1, 30, tzinfo=IST)

        monkeypatch.setattr(store_mod, "datetime", _FakeIstNow)
        # Lot acquired on 2026-04-01 IST succeeds cleanly even when UTC is 2026-03-31
        ledger.import_demat_lots([DematLotImport("GOLDBEES.NS", date(2026, 4, 1), 10, 80.0)])

        # Double harvest plans cannot reuse same sell_tx_id or pre-plan SELL date
        ledger.import_demat_lots(
            [DematLotImport("JUNIORBEES.NS", date(2024, 1, 1), 20, 400.0)],
            as_of_date=date(2027, 3, 20),
        )
        hp = HarvestPlan(
            financial_year="FY2026-27",
            trigger_date=date(2027, 3, 19),
            rebuy_date=date(2027, 3, 22),
            headroom_remaining=100_000.0,
            expected_ltcg_harvested=2_000.0,
            legs=(
                HarvestLeg("JUNIORBEES.NS", "SELL", date(2027, 3, 19), 10, 600.0, 6_000.0, 2_000.0),
                HarvestLeg("JUNIORBEES.NS", "REBUY", date(2027, 3, 22), 10, 600.0, 6_000.0, 0.0),
            ),
            warnings=(),
        )
        p1 = ledger.save_harvest_plan(hp)[0]
        p2 = ledger.save_harvest_plan(hp)[0]
        ledger.record_fill(
            FillRequest(date(2027, 3, 18), "JUNIORBEES.NS", "SELL", 10, 600.0),
        )
        pre_plan_sell_id = int(
            ledger.connection.execute(
                "SELECT id FROM transactions WHERE tx_type = 'SELL' ORDER BY id DESC LIMIT 1"
            ).fetchone()["id"]
        )
        with pytest.raises(TaxValidationError, match="trigger_date"):
            ledger.mark_harvest_sold(p1, pre_plan_sell_id)

        ledger.record_fill(
            FillRequest(date(2027, 3, 19), "JUNIORBEES.NS", "SELL", 10, 600.0),
        )
        valid_sell_id = int(
            ledger.connection.execute(
                "SELECT id FROM transactions WHERE tx_type = 'SELL' ORDER BY id DESC LIMIT 1"
            ).fetchone()["id"]
        )
        ledger.mark_harvest_sold(p1, valid_sell_id)
        with pytest.raises(TaxValidationError):
            ledger.mark_harvest_sold(p2, valid_sell_id)

        # Cross-FY loss carry-forward reduces next FY taxable gain cleanly
        from prism_v2.tax_ledger.contracts import RealizedGainRecord

        fy2_gains = [
            RealizedGainRecord(
                sell_tx_id=9,
                lot_id=9,
                symbol="NIFTYBEES.NS",
                acquired_date=date(2024, 1, 1),
                sold_date=date(2026, 6, 1),
                shares_sold=100,
                buy_unit_cost=100.0,
                sell_unit_net_price=200.0,
                gross_gain=200_000.0,
                is_long_term=True,
                tax_category=TaxCategory.EQUITY_112A,
                financial_year="FY2026-27",
            )
        ]
        summary_with_cf = compute_fy_tax_summary(
            fy2_gains,
            "FY2026-27",
            policy=TaxPolicy(),
            prior_carry_forward_stcl=50_000.0,
            prior_carry_forward_ltcl=25_000.0,
        )
        assert summary_with_cf.taxable_eq_112a_ltcg == pytest.approx(0.0)
        assert summary_with_cf.total_tax == pytest.approx(0.0)
        assert cast(int, 1) == 1
