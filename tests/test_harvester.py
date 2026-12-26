"""Unit tests for March Section 112A T+1 tax-gain harvester (Task 4)."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from prism_v2.market_data.contracts import IST, QuoteSnapshot, QuoteSource
from prism_v2.tax_ledger.contracts import (
    DematLotImport,
    FillRequest,
    HarvestLeg,
    HarvestPlan,
    TaxValidationError,
)
from prism_v2.tax_ledger.harvester import plan_march_harvest
from prism_v2.tax_ledger.sqlite_store import SqliteTaxLedger


def _live_quote(symbol: str, ltp: float) -> QuoteSnapshot:
    trading_sym = symbol.replace(".NS", "-EQ")
    return QuoteSnapshot(
        symbol=symbol,
        trading_symbol=trading_sym,
        token="10576",
        ltp=ltp,
        timestamp_ist=datetime(2027, 3, 19, 11, 0, tzinfo=IST),
        source=QuoteSource.ANGEL_ONE_LIVE,
    )


def test_march_harvest_orders_deterministically_caps_headroom_and_enforces_t_plus_1(
    tmp_path: Path,
) -> None:
    # 2027-03-19 is a Friday -> default rebuy_date = Monday 2027-03-22 + holiday warning
    as_of = date(2027, 3, 19)
    with SqliteTaxLedger(tmp_path / "harvest.db") as ledger:
        ledger.import_demat_lots(
            [
                # Pre-realized FY2026-27 lot sold earlier
                DematLotImport("NIFTYBEES.NS", date(2024, 1, 1), 250, 180.0),
                # Earliest remaining lot: JUNIORBEES 2024-06-01 (gain ₹100/sh * 400 = ₹40,000)
                DematLotImport("JUNIORBEES.NS", date(2024, 6, 1), 400, 600.0),
                # Second lot: NIFTYBEES 2025-01-10 (gain ₹50/sh * 1000 = ₹50,000)
                DematLotImport("NIFTYBEES.NS", date(2025, 1, 10), 1000, 230.0),
                # Third lot: STCG NIFTYBEES 2026-06-01 (must NOT be touched)
                DematLotImport("NIFTYBEES.NS", date(2026, 6, 1), 500, 250.0),
                # MON100 is OVERSEAS_ETF (no Sec 112A exemption, must NOT be touched)
                DematLotImport("MON100.NS", date(2024, 1, 1), 200, 120.0),
            ],
            as_of_date=as_of,
        )
        ledger.record_fill(
            FillRequest(date(2026, 8, 1), "NIFTYBEES.NS", "SELL", shares=250, fill_price=280.0)
        )
        # Realized = (280 - 180) * 250 = ₹25,000; external_ltcg_used = ₹30,000
        # Remaining headroom = 125,000 - 30,000 - 25,000 = ₹70,000
        quotes = {
            "NIFTYBEES.NS": _live_quote("NIFTYBEES.NS", 280.0),
            "JUNIORBEES.NS": _live_quote("JUNIORBEES.NS", 700.0),
        }

        plan = plan_march_harvest(
            ledger,
            quotes,
            as_of,
            external_ltcg_used=30_000.0,
        )

        # JUNIORBEES (2024-06-01): all 400 sh = ₹40,000 LTCG -> remaining = ₹30,000
        # NIFTYBEES (2025-01-10): floor(30,000 / 50) = 600 sh = ₹30,000 LTCG
        assert plan.expected_ltcg_harvested == pytest.approx(70_000.0)
        assert plan.headroom_remaining == pytest.approx(0.0)
        assert plan.rebuy_date == date(2027, 3, 22)
        assert any("holiday" in w.lower() for w in plan.warnings)
        # ₹70,000 cash from August SELL covers round-trip friction -> no false warning
        assert not any("cash buffer" in w.lower() for w in plan.warnings)

        sell_legs = [leg for leg in plan.legs if leg.action == "SELL"]
        rebuy_legs = [leg for leg in plan.legs if leg.action == "REBUY"]
        assert len(sell_legs) == 2
        assert len(rebuy_legs) == 2

        assert sell_legs[0].symbol == "JUNIORBEES.NS"
        assert sell_legs[0].shares == 400
        assert sell_legs[1].symbol == "NIFTYBEES.NS"
        assert sell_legs[1].shares == 600

        for s_leg, r_leg in zip(sell_legs, rebuy_legs, strict=True):
            assert r_leg.symbol == s_leg.symbol
            assert r_leg.shares == s_leg.shares
            assert r_leg.scheduled_date > s_leg.scheduled_date

        # Persist PLANNED -> re-planning excludes PLANNED shares/headroom!
        plan_ids = ledger.save_harvest_plan(plan)
        assert len(plan_ids) == 2
        second_plan = plan_march_harvest(
            ledger, quotes, as_of, external_ltcg_used=30_000.0
        )
        assert second_plan.legs == ()

        # Execute real Day T SELL for plan_ids[0] (JUNIORBEES 400 sh @ 700)
        ledger.record_fill(
            FillRequest(
                as_of,
                "JUNIORBEES.NS",
                "SELL",
                shares=400,
                fill_price=700.0,
                external_ref="harv-sell-jnr",
            )
        )
        sell_tx_id = int(
            ledger.connection.execute(
                "SELECT id FROM transactions WHERE external_ref = 'harv-sell-jnr'"
            ).fetchone()["id"]
        )
        ledger.mark_harvest_sold(plan_ids[0], sell_tx_id=sell_tx_id)

        # SOLD_AWAITING_REBUY row must NOT be double-deducted on top of realized_gains!
        # Remaining headroom = 125k - 30k(ext) - 25k(Aug) - 40k(Mar JNR) = 30k (plan[1])
        # Cancel plan_ids[1] (NIFTYBEES) -> 30k headroom unlocks cleanly!
        ledger.cancel_harvest_plan(plan_ids[1])
        assert len(ledger.list_harvest_plans(status="CANCELLED")) == 1

        after_cancel = plan_march_harvest(
            ledger,
            quotes,
            as_of,
            external_ltcg_used=30_000.0,
            next_trading_date=date(2027, 3, 22),
        )
        assert len(after_cancel.legs) == 2
        assert after_cancel.legs[0].symbol == "NIFTYBEES.NS"
        assert after_cancel.legs[0].shares == 600
        assert after_cancel.expected_ltcg_harvested == pytest.approx(30_000.0)

        # Execute real Day T+1 REBUY for JUNIORBEES -> mark COMPLETED
        ledger.record_fill(
            FillRequest(
                date(2027, 3, 22),
                "JUNIORBEES.NS",
                "BUY",
                shares=400,
                fill_price=700.0,
                external_ref="harv-rebuy-jnr",
            )
        )
        rebuy_tx_id = int(
            ledger.connection.execute(
                "SELECT id FROM transactions WHERE external_ref = 'harv-rebuy-jnr'"
            ).fetchone()["id"]
        )
        ledger.mark_harvest_completed(plan_ids[0], rebuy_tx_id=rebuy_tx_id)
        assert len(ledger.list_harvest_plans(status="COMPLETED")) == 1


def test_harvest_fifo_never_jumps_underwater_or_partial_lots_and_releases_skipped_headroom(
    tmp_path: Path,
) -> None:
    as_of = date(2027, 3, 20)
    with SqliteTaxLedger(tmp_path / "fifo_no_jump.db") as ledger:
        ledger.import_demat_lots(
            [
                # NIFTYBEES Lot 1 is UNDERWATER (unit_cost=300 >= ltp=280) ahead of Lot 2 (cost=200)
                DematLotImport("NIFTYBEES.NS", date(2024, 1, 1), 100, 300.0),
                DematLotImport("NIFTYBEES.NS", date(2024, 6, 1), 100, 200.0),
                # JUNIORBEES Lot 1 (gain ₹100/sh * 1000 = ₹100k); Lot 2 (gain ₹20/sh * 500)
                DematLotImport("JUNIORBEES.NS", date(2024, 2, 1), 1000, 600.0),
                DematLotImport("JUNIORBEES.NS", date(2025, 1, 1), 500, 680.0),
            ],
            as_of_date=as_of,
        )
        quotes = {
            "NIFTYBEES.NS": _live_quote("NIFTYBEES.NS", 280.0),
            "JUNIORBEES.NS": _live_quote("JUNIORBEES.NS", 700.0),
        }

        # Headroom = 125,000 - 24,950 = 100,050:
        # 1) NIFTYBEES MUST produce 0 shares (Lot 1 underwater blocks Lot 2!)
        # 2) JUNIORBEES Lot 1 takes all 1000 sh (100,000), leaving 50 headroom (< 100/sh? wait:
        #    if remaining=50 and Lot 2 gain=20/sh, let's test partial Lot 1 with 1000 sh -> make
        #    headroom = 50,050 so Lot 1 partially fills 500 sh (50,000), leaving 50 headroom!
        #    Partial fill MUST exhaust JUNIORBEES so Lot 2 (₹20/sh) is NOT jumped to!)
        plan = plan_march_harvest(
            ledger,
            quotes,
            as_of,
            external_ltcg_used=74_950.0,  # remaining = 50,050
            next_trading_date=date(2027, 3, 22),
        )
        sell_legs = [leg for leg in plan.legs if leg.action == "SELL"]
        assert len(sell_legs) == 1
        assert sell_legs[0].symbol == "JUNIORBEES.NS"
        assert sell_legs[0].shares == 500
        assert plan.expected_ltcg_harvested == pytest.approx(50_000.0)
        # Zero cash ledger cannot cover T+1 round-trip charges -> warns cleanly
        assert any("cash buffer" in w.lower() for w in plan.warnings)


def test_harvest_skipped_small_leg_releases_headroom_and_validates_transitions(
    tmp_path: Path,
) -> None:
    as_of = date(2027, 3, 20)
    with SqliteTaxLedger(tmp_path / "skip_release.db") as ledger:
        ledger.import_demat_lots(
            [
                # Earliest lot: NIFTYBEES 10 sh @ 200 (value ₹2,800 < ₹5,000 -> skipped! ₹800 gain)
                DematLotImport("NIFTYBEES.NS", date(2024, 1, 1), 10, 200.0),
                # Next lot: JUNIORBEES 50 sh @ 600 (value ₹35,000, gain ₹5,000)
                DematLotImport("JUNIORBEES.NS", date(2024, 6, 1), 50, 600.0),
            ],
            as_of_date=as_of,
        )
        quotes = {
            "NIFTYBEES.NS": _live_quote("NIFTYBEES.NS", 280.0),
            "JUNIORBEES.NS": _live_quote("JUNIORBEES.NS", 700.0),
        }
        # Total headroom = 5,000; NIFTYBEES skipped (< ₹5,000) must release its ₹800 headroom
        # so JUNIORBEES can use the full ₹5,000!
        plan = plan_march_harvest(
            ledger,
            quotes,
            as_of,
            external_ltcg_used=120_000.0,
            next_trading_date=date(2027, 3, 22),
        )
        sell_legs = [leg for leg in plan.legs if leg.action == "SELL"]
        assert len(sell_legs) == 1
        assert sell_legs[0].symbol == "JUNIORBEES.NS"
        assert sell_legs[0].shares == 50
        assert plan.expected_ltcg_harvested == pytest.approx(5_000.0)

        # Negative harvest_plans validation & transition tests (TaxValidationError)
        bad_plan = HarvestPlan(
            financial_year="FY2026-27",
            trigger_date=as_of,
            rebuy_date=as_of,
            headroom_remaining=0.0,
            expected_ltcg_harvested=5_000.0,
            legs=(
                HarvestLeg("JUNIORBEES.NS", "SELL", as_of, 50, 700.0, 35_000.0, 5_000.0),
                HarvestLeg("JUNIORBEES.NS", "REBUY", as_of, 50, 700.0, 35_000.0, 0.0),
            ),
            warnings=(),
        )
        with pytest.raises(TaxValidationError):
            ledger.save_harvest_plan(bad_plan)

        plan_ids = ledger.save_harvest_plan(plan)
        with pytest.raises(TaxValidationError):
            ledger.mark_harvest_sold(plan_ids[0], sell_tx_id=99999)
        with pytest.raises(TaxValidationError):
            ledger.mark_harvest_sold(plan_ids[0], sell_tx_id=1)  # tx 1 is IMPORT, not SELL!

        # Same-day rebuy rejected on mark_harvest_completed
        ledger.record_fill(
            FillRequest(as_of, "JUNIORBEES.NS", "SELL", shares=50, fill_price=700.0)
        )
        sell_id = int(
            ledger.connection.execute(
                "SELECT id FROM transactions WHERE tx_type = 'SELL'"
            ).fetchone()["id"]
        )
        ledger.mark_harvest_sold(plan_ids[0], sell_tx_id=sell_id)
        ledger.record_fill(
            FillRequest(as_of, "JUNIORBEES.NS", "BUY", shares=50, fill_price=700.0)
        )
        same_day_buy = int(
            ledger.connection.execute(
                "SELECT id FROM transactions WHERE tx_type = 'BUY'"
            ).fetchone()["id"]
        )
        with pytest.raises(TaxValidationError, match="after"):
            ledger.mark_harvest_completed(plan_ids[0], rebuy_tx_id=same_day_buy)


def test_harvest_viability_gates_and_quote_validation(tmp_path: Path) -> None:
    as_of = date(2027, 3, 20)
    with SqliteTaxLedger(tmp_path / "gates.db") as ledger:
        ledger.import_demat_lots(
            [
                DematLotImport("NIFTYBEES.NS", date(2025, 1, 1), 10, 200.0),
                DematLotImport("JUNIORBEES.NS", date(2025, 1, 1), 50, 699.0),
            ],
            as_of_date=as_of,
        )
        quotes = {
            "NIFTYBEES.NS": _live_quote("NIFTYBEES.NS", 280.0),
            "JUNIORBEES.NS": _live_quote("JUNIORBEES.NS", 700.0),
        }

        blocked = plan_march_harvest(
            ledger, quotes, as_of, next_trading_date=date(2027, 3, 23)
        )
        assert blocked.legs == ()

        small_ok = plan_march_harvest(
            ledger,
            quotes,
            as_of,
            allow_small_harvest=True,
            next_trading_date=date(2027, 3, 23),
        )
        assert len(small_ok.legs) == 2
        assert small_ok.legs[0].symbol == "NIFTYBEES.NS"

        # Mismatched quote key vs snap.symbol rejected
        bad_key_quotes = {
            "NIFTYBEES.NS": _live_quote("JUNIORBEES.NS", 280.0),
            "JUNIORBEES.NS": _live_quote("JUNIORBEES.NS", 700.0),
        }
        with pytest.raises(TaxValidationError, match="mismatch"):
            plan_march_harvest(ledger, bad_key_quotes, as_of)

        stale_quotes = {
            "NIFTYBEES.NS": QuoteSnapshot(
                symbol="NIFTYBEES.NS",
                trading_symbol="NIFTYBEES-EQ",
                token="10576",
                ltp=280.0,
                timestamp_ist=datetime(2027, 3, 19, 15, 30, tzinfo=IST),
                source=QuoteSource.LOCAL_FALLBACK_STALE,
            ),
            "JUNIORBEES.NS": _live_quote("JUNIORBEES.NS", 700.0),
        }
        with pytest.raises(TaxValidationError, match="ANGEL_ONE_LIVE"):
            plan_march_harvest(ledger, stale_quotes, as_of, require_live_quotes=True)


def test_prior_fy_uncancelled_planned_does_not_block_next_fy_harvest(tmp_path: Path) -> None:
    with SqliteTaxLedger(tmp_path / "stale_plan.db") as ledger:
        ledger.import_demat_lots(
            [DematLotImport("NIFTYBEES.NS", date(2024, 1, 1), 100, 150.0)],
            as_of_date=date(2026, 3, 19),
        )
        old_plan = HarvestPlan(
            financial_year="FY2025-26",
            trigger_date=date(2026, 3, 19),
            rebuy_date=date(2026, 3, 20),
            headroom_remaining=100_000.0,
            expected_ltcg_harvested=10_000.0,
            legs=(
                HarvestLeg(
                    "NIFTYBEES.NS", "SELL", date(2026, 3, 19), 100, 250.0, 25_000.0, 10_000.0
                ),
                HarvestLeg(
                    "NIFTYBEES.NS", "REBUY", date(2026, 3, 20), 100, 250.0, 25_000.0, 0.0
                ),
            ),
            warnings=(),
        )
        ledger.save_harvest_plan(old_plan)

        new_plan = plan_march_harvest(
            ledger,
            {"NIFTYBEES.NS": _live_quote("NIFTYBEES.NS", 300.0)},
            date(2027, 3, 19),
            next_trading_date=date(2027, 3, 22),
        )
        assert len(new_plan.legs) == 2
        assert new_plan.legs[0].shares == 100
        assert any("prior fy" in w.lower() or "uncancelled" in w.lower() for w in new_plan.warnings)
