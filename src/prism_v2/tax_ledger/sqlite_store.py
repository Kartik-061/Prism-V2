"""Atomic SQLite FIFO tax-lot ledger with SHA-256 external_ref idempotency."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Self

from prism_v2.market_data.contracts import IST, TaxCategory
from prism_v2.market_data.universe import get_instrument, normalize_symbol
from prism_v2.tax_ledger.contracts import (
    ChronologicalOrderError,
    DematLotImport,
    FillRequest,
    FyTaxSummary,
    HarvestLeg,
    HarvestPlan,
    IdempotencyConflictError,
    InsufficientCashError,
    InsufficientHoldingsError,
    PortfolioState,
    RealizedGainRecord,
    TaxLot,
    TaxPolicy,
    TaxValidationError,
)
from prism_v2.tax_ledger.tax_rules import (
    compute_fy_tax_summary,
    indian_fy,
    is_long_term,
    validate_exact_date,
    validate_financial_year,
)

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS account_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        cash_balance REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tx_date TEXT NOT NULL,
        tx_type TEXT NOT NULL CHECK (tx_type IN ('DEPOSIT', 'BUY', 'SELL', 'IMPORT', 'TAX')),
        symbol TEXT,
        shares INTEGER,
        price REAL,
        statutory_cost REAL NOT NULL DEFAULT 0.0,
        net_cash_delta REAL NOT NULL,
        external_ref TEXT UNIQUE,
        notes TEXT NOT NULL DEFAULT '',
        created_at_ist TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        buy_tx_id INTEGER REFERENCES transactions(id) ON DELETE RESTRICT,
        symbol TEXT NOT NULL,
        acquired_date TEXT NOT NULL,
        original_shares INTEGER NOT NULL CHECK (original_shares > 0),
        remaining_shares INTEGER NOT NULL CHECK (remaining_shares >= 0),
        unit_cost REAL NOT NULL CHECK (unit_cost > 0),
        tax_category TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_lots_fifo_open
        ON lots(symbol, acquired_date, id)
        WHERE remaining_shares > 0
    """,
    """
    CREATE TABLE IF NOT EXISTS realized_gains (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sell_tx_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE RESTRICT,
        lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE RESTRICT,
        symbol TEXT NOT NULL,
        acquired_date TEXT NOT NULL,
        sold_date TEXT NOT NULL,
        shares_sold INTEGER NOT NULL CHECK (shares_sold > 0),
        buy_unit_cost REAL NOT NULL,
        sell_unit_net_price REAL NOT NULL,
        gross_gain REAL NOT NULL,
        is_long_term INTEGER NOT NULL CHECK (is_long_term IN (0, 1)),
        tax_category TEXT NOT NULL,
        financial_year TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_realized_fy
        ON realized_gains(financial_year, tax_category)
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        external_ref TEXT PRIMARY KEY,
        operation TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        response_json TEXT NOT NULL,
        created_at_ist TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS harvest_plans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        financial_year TEXT NOT NULL,
        trigger_date TEXT NOT NULL,
        rebuy_date TEXT NOT NULL,
        symbol TEXT NOT NULL,
        shares INTEGER NOT NULL CHECK (shares > 0),
        limit_price REAL NOT NULL CHECK (limit_price > 0),
        estimated_ltcg REAL NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN ('PLANNED', 'SOLD_AWAITING_REBUY', 'COMPLETED', 'CANCELLED')
        ),
        sell_tx_id INTEGER REFERENCES transactions(id) ON DELETE RESTRICT,
        rebuy_tx_id INTEGER REFERENCES transactions(id) ON DELETE RESTRICT,
        created_at_ist TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_harvest_sell_tx_unique
        ON harvest_plans(sell_tx_id) WHERE sell_tx_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_harvest_rebuy_tx_unique
        ON harvest_plans(rebuy_tx_id) WHERE rebuy_tx_id IS NOT NULL
    """,
)

_HARVEST_STATUSES = frozenset({"PLANNED", "SOLD_AWAITING_REBUY", "COMPLETED", "CANCELLED"})
MAX_INT64: int = (1 << 63) - 1
MAX_MONETARY_AMOUNT: float = 1e12


def _now_ist_iso() -> str:
    return datetime.now(IST).isoformat()


def _fmt_float(value: float) -> str:
    norm = 0.0 if value == 0.0 else float(value)
    return repr(norm)


def _normalize_external_ref(external_ref: str | None) -> str | None:
    if external_ref is None:
        return None
    clean_ref = external_ref.strip()
    if not clean_ref:
        raise TaxValidationError("external_ref cannot be empty whitespace when supplied")
    return clean_ref


def _canonical_hash(operation: str, payload: object) -> str:
    encoded = json.dumps(
        {"op": operation, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_positive_finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaxValidationError(f"{name} must be a finite positive number")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0 or num > MAX_MONETARY_AMOUNT:
        raise TaxValidationError(
            f"{name} must be finite, > 0, and <= {MAX_MONETARY_AMOUNT:g}, got {value!r}"
        )
    return num


def _validate_non_negative_finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaxValidationError(f"{name} must be a finite non-negative number")
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > MAX_MONETARY_AMOUNT:
        raise TaxValidationError(
            f"{name} must be finite, >= 0, and <= {MAX_MONETARY_AMOUNT:g}, got {value!r}"
        )
    return num


def _validate_positive_int(value: object, name: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value <= 0
        or value > MAX_INT64
    ):
        raise TaxValidationError(
            f"{name} must be an integer in [1, {MAX_INT64}], got {value!r}"
        )
    return value


def _gains_to_dicts(records: Sequence[RealizedGainRecord]) -> list[dict[str, object]]:
    return [
        {
            "sell_tx_id": r.sell_tx_id,
            "lot_id": r.lot_id,
            "symbol": r.symbol,
            "acquired_date": r.acquired_date.isoformat(),
            "sold_date": r.sold_date.isoformat(),
            "shares_sold": r.shares_sold,
            "buy_unit_cost": r.buy_unit_cost,
            "sell_unit_net_price": r.sell_unit_net_price,
            "gross_gain": r.gross_gain,
            "is_long_term": r.is_long_term,
            "tax_category": r.tax_category.value,
            "financial_year": r.financial_year,
        }
        for r in records
    ]


def _dicts_to_gains(parsed: object) -> list[RealizedGainRecord]:
    if not isinstance(parsed, list):
        return []
    return [
        RealizedGainRecord(
            sell_tx_id=int(item["sell_tx_id"]),
            lot_id=int(item["lot_id"]),
            symbol=str(item["symbol"]),
            acquired_date=date.fromisoformat(str(item["acquired_date"])),
            sold_date=date.fromisoformat(str(item["sold_date"])),
            shares_sold=int(item["shares_sold"]),
            buy_unit_cost=float(item["buy_unit_cost"]),
            sell_unit_net_price=float(item["sell_unit_net_price"]),
            gross_gain=float(item["gross_gain"]),
            is_long_term=bool(item["is_long_term"]),
            tax_category=TaxCategory(str(item["tax_category"])),
            financial_year=str(item["financial_year"]),
        )
        for item in parsed
    ]


def _serialize_gains(records: Sequence[RealizedGainRecord]) -> str:
    return json.dumps(_gains_to_dicts(records), separators=(",", ":"))


def _deserialize_gains(raw_json: str) -> list[RealizedGainRecord]:
    return _dicts_to_gains(json.loads(raw_json))


def _row_to_lot(row: sqlite3.Row) -> TaxLot:
    return TaxLot(
        lot_id=int(row["id"]),
        symbol=str(row["symbol"]),
        acquired_date=date.fromisoformat(str(row["acquired_date"])),
        original_shares=int(row["original_shares"]),
        remaining_shares=int(row["remaining_shares"]),
        unit_cost=float(row["unit_cost"]),
        tax_category=TaxCategory(str(row["tax_category"])),
    )


class SqliteTaxLedger:
    """Atomic SQLite FIFO tax-lot and cash ledger shared by CLI and backtest."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
        if isinstance(db_path, str):
            clean_path = db_path.strip()
            if not clean_path:
                raise TaxValidationError("db_path cannot be empty or whitespace")
            raw_path = clean_path
        elif isinstance(db_path, Path):
            if not db_path.parts:
                raise TaxValidationError("db_path Path cannot be empty")
            raw_path = str(db_path)
        else:
            raise TaxValidationError(f"Unsupported db_path type: {type(db_path).__name__}")

        self.db_path = db_path
        is_memory = raw_path == ":memory:"
        if not is_memory:
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(raw_path, timeout=10.0, isolation_level=None)
        try:
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            if not is_memory:
                self._conn.execute("PRAGMA journal_mode = WAL;")

            with self._atomic():
                for stmt in _SCHEMA_STATEMENTS:
                    self._conn.execute(stmt)
                self._conn.execute(
                    "INSERT OR IGNORE INTO account_state (id, cash_balance) VALUES (1, 0.0)"
                )
        except BaseException:
            self._conn.close()
            raise

    @property
    def connection(self) -> sqlite3.Connection:
        """Expose underlying SQLite connection for inspection in tests/diagnostics."""
        return self._conn

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def _atomic(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE;")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK;")
            raise
        else:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT;")

    @contextmanager
    def _read_tx(self) -> Iterator[None]:
        if self._conn.in_transaction:
            yield
            return
        self._conn.execute("BEGIN DEFERRED;")
        try:
            yield
        except BaseException:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    def _check_idempotency(
        self,
        external_ref: str | None,
        operation: str,
        payload_hash: str,
    ) -> str | None:
        """Return cached response_json on replay, None if unseen, or raise on conflict."""
        if external_ref is None:
            return None
        clean_ref = external_ref.strip()
        if not clean_ref:
            raise TaxValidationError("external_ref cannot be empty whitespace when supplied")
        row = self._conn.execute(
            "SELECT operation, payload_hash, response_json FROM idempotency_keys "
            "WHERE external_ref = ?",
            (clean_ref,),
        ).fetchone()
        if row is None:
            return None
        if row["operation"] != operation or row["payload_hash"] != payload_hash:
            raise IdempotencyConflictError(
                f"Idempotency key '{clean_ref}' reused with a different payload or operation",
                details={"external_ref": clean_ref, "operation": operation},
            )
        return str(row["response_json"])

    def _save_idempotency(
        self,
        external_ref: str | None,
        operation: str,
        payload_hash: str,
        response_json: str,
    ) -> None:
        if external_ref is None:
            return
        self._conn.execute(
            "INSERT INTO idempotency_keys "
            "(external_ref, operation, payload_hash, response_json, created_at_ist) "
            "VALUES (?, ?, ?, ?, ?)",
            (external_ref.strip(), operation, payload_hash, response_json, _now_ist_iso()),
        )

    def _current_cash(self) -> float:
        row = self._conn.execute(
            "SELECT cash_balance FROM account_state WHERE id = 1"
        ).fetchone()
        return float(row["cash_balance"]) if row is not None else 0.0

    def _insert_cash_deposit(
        self,
        clean_date: date,
        amt: float,
        clean_ref: str | None,
        notes: str,
    ) -> int:
        cash_after = self._current_cash() + amt
        if not math.isfinite(cash_after) or cash_after > MAX_MONETARY_AMOUNT:
            raise TaxValidationError("Deposit exceeds maximum supported ledger cash balance")
        cur = self._conn.execute(
            "INSERT INTO transactions "
            "(tx_date, tx_type, symbol, shares, price, statutory_cost, "
            "net_cash_delta, external_ref, notes, created_at_ist) "
            "VALUES (?, 'DEPOSIT', NULL, NULL, NULL, 0.0, ?, ?, ?, ?)",
            (clean_date.isoformat(), amt, clean_ref, notes, _now_ist_iso()),
        )
        tx_id = int(cur.lastrowid or 0)
        self._conn.execute(
            "UPDATE account_state SET cash_balance = cash_balance + ? WHERE id = 1",
            (amt,),
        )
        return tx_id

    def record_cash_deposit(
        self,
        tx_date: date,
        amount: float,
        *,
        external_ref: str | None = None,
        notes: str = "",
    ) -> int:
        """Atomically record a positive cash inflow into the ledger."""
        clean_date = validate_exact_date(tx_date, "tx_date")
        amt = _validate_positive_finite(amount, "amount")
        clean_ref = _normalize_external_ref(external_ref)
        payload_hash = _canonical_hash(
            "DEPOSIT",
            {"tx_date": clean_date.isoformat(), "amount": _fmt_float(amt), "notes": notes},
        )

        with self._atomic():
            cached = self._check_idempotency(clean_ref, "DEPOSIT", payload_hash)
            if cached is not None:
                return int(json.loads(cached)["tx_id"])

            tx_id = self._insert_cash_deposit(clean_date, amt, clean_ref, notes)
            self._save_idempotency(
                clean_ref,
                "DEPOSIT",
                payload_hash,
                json.dumps({"tx_id": tx_id}),
            )
            return tx_id

    def record_tax_payment(
        self,
        tx_date: date,
        amount: float,
        *,
        external_ref: str | None = None,
        notes: str = "",
    ) -> int:
        """Atomically record an internal cash tax payment (0 < amount <= cash_balance)."""
        clean_date = validate_exact_date(tx_date, "tx_date")
        amt = _validate_positive_finite(amount, "amount")
        clean_ref = _normalize_external_ref(external_ref)
        payload_hash = _canonical_hash(
            "TAX_PAYMENT",
            {"tx_date": clean_date.isoformat(), "amount": _fmt_float(amt), "notes": notes},
        )

        with self._atomic():
            cached = self._check_idempotency(clean_ref, "TAX_PAYMENT", payload_hash)
            if cached is not None:
                return int(json.loads(cached)["tx_id"])

            cash_now = self._current_cash()
            if cash_now < amt:
                raise InsufficientCashError(
                    f"Insufficient cash for tax payment: need ₹{amt:,.2f}, have ₹{cash_now:,.2f}",
                    details={"required": amt, "available": cash_now},
                )

            cur = self._conn.execute(
                "INSERT INTO transactions "
                "(tx_date, tx_type, symbol, shares, price, statutory_cost, "
                "net_cash_delta, external_ref, notes, created_at_ist) "
                "VALUES (?, 'TAX', NULL, NULL, NULL, 0.0, ?, ?, ?, ?)",
                (clean_date.isoformat(), -amt, clean_ref, notes, _now_ist_iso()),
            )
            tx_id = int(cur.lastrowid or 0)
            self._conn.execute(
                "UPDATE account_state SET cash_balance = cash_balance - ? WHERE id = 1",
                (amt,),
            )
            self._save_idempotency(
                clean_ref,
                "TAX_PAYMENT",
                payload_hash,
                json.dumps({"tx_id": tx_id}),
            )
            return tx_id

    def _max_sold_date_for_symbol(self, canonical_sym: str) -> date | None:
        row = self._conn.execute(
            "SELECT MAX(sold_date) AS max_sold FROM realized_gains WHERE symbol = ?",
            (canonical_sym,),
        ).fetchone()
        if row is None or row["max_sold"] is None:
            return None
        return date.fromisoformat(str(row["max_sold"]))

    def _execute_buy(
        self,
        fill: FillRequest,
        canonical_sym: str,
        tax_category: TaxCategory,
        shares: int,
        price: float,
        stat_cost: float,
        clean_ref: str | None,
        *,
        allow_negative_cash: bool,
    ) -> tuple[int, list[RealizedGainRecord]]:
        max_sold = self._max_sold_date_for_symbol(canonical_sym)
        if max_sold is not None and fill.trade_date < max_sold:
            raise ChronologicalOrderError(
                f"BUY date {fill.trade_date} precedes existing SELL date {max_sold} "
                f"for {canonical_sym}",
                details={
                    "symbol": canonical_sym,
                    "trade_date": str(fill.trade_date),
                    "max_sold": str(max_sold),
                },
            )

        total_outlay = shares * price + stat_cost
        if not math.isfinite(total_outlay) or total_outlay > MAX_MONETARY_AMOUNT:
            raise TaxValidationError(
                f"BUY outlay for {canonical_sym} exceeds maximum supported monetary amount"
            )
        cash_now = self._current_cash()
        if not allow_negative_cash and cash_now < total_outlay:
            raise InsufficientCashError(
                f"Insufficient cash for BUY {canonical_sym}: need ₹{total_outlay:,.2f}, "
                f"have ₹{cash_now:,.2f}",
                details={"required": total_outlay, "available": cash_now},
            )

        cur = self._conn.execute(
            "INSERT INTO transactions "
            "(tx_date, tx_type, symbol, shares, price, statutory_cost, "
            "net_cash_delta, external_ref, notes, created_at_ist) "
            "VALUES (?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fill.trade_date.isoformat(),
                canonical_sym,
                shares,
                price,
                stat_cost,
                -total_outlay,
                clean_ref,
                fill.notes,
                _now_ist_iso(),
            ),
        )
        buy_tx_id = int(cur.lastrowid or 0)
        unit_cost = total_outlay / shares
        self._conn.execute(
            "INSERT INTO lots "
            "(buy_tx_id, symbol, acquired_date, original_shares, "
            "remaining_shares, unit_cost, tax_category) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                buy_tx_id,
                canonical_sym,
                fill.trade_date.isoformat(),
                shares,
                shares,
                unit_cost,
                tax_category.value,
            ),
        )
        self._conn.execute(
            "UPDATE account_state SET cash_balance = cash_balance - ? WHERE id = 1",
            (total_outlay,),
        )
        return buy_tx_id, []

    def _execute_sell(
        self,
        fill: FillRequest,
        canonical_sym: str,
        shares: int,
        price: float,
        stat_cost: float,
        clean_ref: str | None,
    ) -> tuple[int, list[RealizedGainRecord]]:
        lot_rows = self._conn.execute(
            "SELECT id, symbol, acquired_date, original_shares, remaining_shares, "
            "unit_cost, tax_category "
            "FROM lots WHERE symbol = ? AND remaining_shares > 0 "
            "ORDER BY acquired_date ASC, id ASC",
            (canonical_sym,),
        ).fetchall()

        open_lots = [_row_to_lot(r) for r in lot_rows]
        available_shares = sum(lot.remaining_shares for lot in open_lots)
        if available_shares < shares:
            raise InsufficientHoldingsError(
                f"Insufficient holdings for SELL {canonical_sym}: want {shares}, "
                f"have {available_shares}",
                details={
                    "symbol": canonical_sym,
                    "requested": shares,
                    "available": available_shares,
                },
            )

        net_proceeds = shares * price - stat_cost
        sell_unit_net_price = net_proceeds / shares
        fy = indian_fy(fill.trade_date)

        cur = self._conn.execute(
            "INSERT INTO transactions "
            "(tx_date, tx_type, symbol, shares, price, statutory_cost, "
            "net_cash_delta, external_ref, notes, created_at_ist) "
            "VALUES (?, 'SELL', ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fill.trade_date.isoformat(),
                canonical_sym,
                shares,
                price,
                stat_cost,
                net_proceeds,
                clean_ref,
                fill.notes,
                _now_ist_iso(),
            ),
        )
        sell_tx_id = int(cur.lastrowid or 0)

        gains: list[RealizedGainRecord] = []
        remaining_to_sell = shares
        for lot in open_lots:
            if remaining_to_sell == 0:
                break
            if lot.acquired_date > fill.trade_date:
                raise ChronologicalOrderError(
                    f"SELL date {fill.trade_date} precedes FIFO lot #{lot.lot_id} "
                    f"acquired {lot.acquired_date}",
                    details={"lot_id": lot.lot_id, "acquired_date": str(lot.acquired_date)},
                )
            take = min(remaining_to_sell, lot.remaining_shares)
            lt = is_long_term(lot.acquired_date, fill.trade_date)
            gross_gain = (sell_unit_net_price - lot.unit_cost) * take

            self._conn.execute(
                "UPDATE lots SET remaining_shares = remaining_shares - ? WHERE id = ?",
                (take, lot.lot_id),
            )
            self._conn.execute(
                "INSERT INTO realized_gains "
                "(sell_tx_id, lot_id, symbol, acquired_date, sold_date, shares_sold, "
                "buy_unit_cost, sell_unit_net_price, gross_gain, is_long_term, "
                "tax_category, financial_year) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sell_tx_id,
                    lot.lot_id,
                    canonical_sym,
                    lot.acquired_date.isoformat(),
                    fill.trade_date.isoformat(),
                    take,
                    lot.unit_cost,
                    sell_unit_net_price,
                    gross_gain,
                    1 if lt else 0,
                    lot.tax_category.value,
                    fy,
                ),
            )
            gains.append(
                RealizedGainRecord(
                    sell_tx_id=sell_tx_id,
                    lot_id=lot.lot_id,
                    symbol=canonical_sym,
                    acquired_date=lot.acquired_date,
                    sold_date=fill.trade_date,
                    shares_sold=take,
                    buy_unit_cost=lot.unit_cost,
                    sell_unit_net_price=sell_unit_net_price,
                    gross_gain=gross_gain,
                    is_long_term=lt,
                    tax_category=lot.tax_category,
                    financial_year=fy,
                )
            )
            remaining_to_sell -= take

        self._conn.execute(
            "UPDATE account_state SET cash_balance = cash_balance + ? WHERE id = 1",
            (net_proceeds,),
        )
        return sell_tx_id, gains

    def _validate_fill_args(
        self, fill: FillRequest
    ) -> tuple[date, str, TaxCategory, int, float, float, str | None]:
        trade_dt = validate_exact_date(fill.trade_date, "trade_date")
        canonical_sym = normalize_symbol(fill.symbol)
        spec = get_instrument(canonical_sym)
        if spec.tax_category == TaxCategory.NONE:
            raise TaxValidationError(
                f"Benchmark/non-investable symbol '{canonical_sym}' cannot be traded"
            )
        shares = _validate_positive_int(fill.shares, "shares")
        price = _validate_positive_finite(fill.fill_price, "fill_price")
        stat_cost = _validate_non_negative_finite(fill.statutory_cost, "statutory_cost")
        clean_ref = _normalize_external_ref(fill.external_ref)

        if fill.side not in {"BUY", "SELL"}:
            raise TaxValidationError(f"Unsupported fill side: {fill.side!r}")
        if fill.side == "SELL" and stat_cost > shares * price:
            raise TaxValidationError(
                f"SELL statutory_cost ({stat_cost:.2f}) exceeds gross proceeds "
                f"({shares * price:.2f})"
            )
        return trade_dt, canonical_sym, spec.tax_category, shares, price, stat_cost, clean_ref

    def record_fill(
        self,
        fill: FillRequest,
        *,
        allow_negative_cash: bool = False,
    ) -> list[RealizedGainRecord]:
        """Atomically record a confirmed BUY or SELL execution fill."""
        trade_dt, canonical_sym, tax_cat, shares, price, stat_cost, clean_ref = (
            self._validate_fill_args(fill)
        )
        payload_hash = _canonical_hash(
            f"FILL_{fill.side}",
            {
                "trade_date": trade_dt.isoformat(),
                "symbol": canonical_sym,
                "side": fill.side,
                "shares": shares,
                "fill_price": _fmt_float(price),
                "statutory_cost": _fmt_float(stat_cost),
                "allow_negative_cash": bool(allow_negative_cash),
                "notes": fill.notes,
            },
        )

        with self._atomic():
            cached = self._check_idempotency(
                clean_ref, f"FILL_{fill.side}", payload_hash
            )
            if cached is not None:
                return _deserialize_gains(cached)

            if fill.side == "BUY":
                _, gains = self._execute_buy(
                    fill,
                    canonical_sym,
                    tax_cat,
                    shares,
                    price,
                    stat_cost,
                    clean_ref,
                    allow_negative_cash=allow_negative_cash,
                )
            else:
                _, gains = self._execute_sell(
                    fill, canonical_sym, shares, price, stat_cost, clean_ref
                )

            self._save_idempotency(
                clean_ref,
                f"FILL_{fill.side}",
                payload_hash,
                _serialize_gains(gains),
            )
            return gains

    def record_fill_atomic(
        self,
        fill: FillRequest,
        *,
        deposit_amount: float = 0.0,
        harvest_plan_id: int | None = None,
        allow_negative_cash: bool = False,
    ) -> tuple[int, list[RealizedGainRecord]]:
        """Atomically deposit cash (if > 0), record BUY/SELL fill, and advance harvest plan."""
        trade_dt, canonical_sym, tax_cat, shares, price, stat_cost, clean_ref = (
            self._validate_fill_args(fill)
        )
        deposit_amt = _validate_non_negative_finite(deposit_amount, "deposit_amount")
        clean_plan_id = (
            _validate_positive_int(harvest_plan_id, "harvest_plan_id")
            if harvest_plan_id is not None
            else None
        )
        op_name = f"FILL_ATOMIC_{fill.side}"
        payload_hash = _canonical_hash(
            op_name,
            {
                "trade_date": trade_dt.isoformat(),
                "symbol": canonical_sym,
                "side": fill.side,
                "shares": shares,
                "fill_price": _fmt_float(price),
                "statutory_cost": _fmt_float(stat_cost),
                "deposit_amount": _fmt_float(deposit_amt),
                "harvest_plan_id": clean_plan_id,
                "allow_negative_cash": bool(allow_negative_cash),
                "notes": fill.notes,
            },
        )

        with self._atomic():
            cached = self._check_idempotency(clean_ref, op_name, payload_hash)
            if cached is not None:
                parsed = json.loads(cached)
                return int(parsed["tx_id"]), _dicts_to_gains(parsed["gains"])

            if deposit_amt > 0.0:
                self._insert_cash_deposit(trade_dt, deposit_amt, None, fill.notes)

            if fill.side == "BUY":
                tx_id, gains = self._execute_buy(
                    fill,
                    canonical_sym,
                    tax_cat,
                    shares,
                    price,
                    stat_cost,
                    clean_ref,
                    allow_negative_cash=allow_negative_cash,
                )
                if clean_plan_id is not None:
                    self._apply_harvest_completed(clean_plan_id, tx_id)
            else:
                tx_id, gains = self._execute_sell(
                    fill, canonical_sym, shares, price, stat_cost, clean_ref
                )
                if clean_plan_id is not None:
                    self._apply_harvest_sold(clean_plan_id, tx_id)

            response_json = json.dumps(
                {"tx_id": tx_id, "gains": _gains_to_dicts(gains)},
                separators=(",", ":"),
            )
            self._save_idempotency(clean_ref, op_name, payload_hash, response_json)
            return tx_id, gains

    def import_demat_lots(
        self,
        lots: Sequence[DematLotImport],
        *,
        external_ref: str | None = None,
        as_of_date: date | None = None,
    ) -> int:
        """Atomically import existing Demat lots without altering cash_balance."""
        if not lots:
            raise TaxValidationError("import_demat_lots requires at least one lot")
        cutoff = (
            validate_exact_date(as_of_date, "as_of_date")
            if as_of_date is not None
            else datetime.now(IST).date()
        )
        clean_ref = _normalize_external_ref(external_ref)
        normalized_items: list[tuple[str, TaxCategory, date, int, float, str]] = []
        canonical_payload: list[dict[str, object]] = []
        min_acq_by_sym: dict[str, date] = {}

        for item in lots:
            acq_dt = validate_exact_date(item.acquired_date, "acquired_date")
            canonical_sym = normalize_symbol(item.symbol)
            spec = get_instrument(canonical_sym)
            if spec.tax_category == TaxCategory.NONE:
                raise TaxValidationError(
                    f"Benchmark/non-investable symbol '{canonical_sym}' cannot be imported"
                )
            shares = _validate_positive_int(item.shares, "shares")
            unit_cost = _validate_positive_finite(item.unit_cost, "unit_cost")
            if acq_dt > cutoff:
                raise TaxValidationError(
                    f"Imported lot acquired_date {acq_dt} exceeds {cutoff}"
                )
            prev_min = min_acq_by_sym.get(canonical_sym)
            if prev_min is None or acq_dt < prev_min:
                min_acq_by_sym[canonical_sym] = acq_dt

            normalized_items.append(
                (
                    canonical_sym,
                    spec.tax_category,
                    acq_dt,
                    shares,
                    unit_cost,
                    item.notes,
                )
            )
            canonical_payload.append(
                {
                    "symbol": canonical_sym,
                    "acquired_date": acq_dt.isoformat(),
                    "shares": shares,
                    "unit_cost": _fmt_float(unit_cost),
                    "notes": item.notes,
                }
            )

        payload_hash = _canonical_hash(
            "IMPORT_LOTS",
            {"as_of_date": cutoff.isoformat(), "items": canonical_payload},
        )

        with self._atomic():
            cached = self._check_idempotency(clean_ref, "IMPORT_LOTS", payload_hash)
            if cached is not None:
                return int(json.loads(cached)["imported_count"])

            for sym, min_acq in min_acq_by_sym.items():
                max_sold = self._max_sold_date_for_symbol(sym)
                if max_sold is not None and min_acq < max_sold:
                    raise ChronologicalOrderError(
                        f"Imported lot date {min_acq} precedes existing SELL date {max_sold} "
                        f"for {sym}",
                        details={
                            "symbol": sym,
                            "acquired_date": str(min_acq),
                            "max_sold": str(max_sold),
                        },
                    )

            for sym, tax_cat, acq_dt, sh, u_cost, notes in normalized_items:
                cur = self._conn.execute(
                    "INSERT INTO transactions "
                    "(tx_date, tx_type, symbol, shares, price, statutory_cost, "
                    "net_cash_delta, external_ref, notes, created_at_ist) "
                    "VALUES (?, 'IMPORT', ?, ?, ?, 0.0, 0.0, NULL, ?, ?)",
                    (acq_dt.isoformat(), sym, sh, u_cost, notes, _now_ist_iso()),
                )
                tx_id = int(cur.lastrowid or 0)
                self._conn.execute(
                    "INSERT INTO lots "
                    "(buy_tx_id, symbol, acquired_date, original_shares, "
                    "remaining_shares, unit_cost, tax_category) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (tx_id, sym, acq_dt.isoformat(), sh, sh, u_cost, tax_cat.value),
                )

            count = len(normalized_items)
            self._save_idempotency(
                clean_ref,
                "IMPORT_LOTS",
                payload_hash,
                json.dumps({"imported_count": count}),
            )
            return count

    def get_holdings(self) -> dict[str, int]:
        """Return active share count per symbol from open FIFO lots."""
        with self._read_tx():
            rows = self._conn.execute(
                "SELECT symbol, SUM(remaining_shares) AS total_shares "
                "FROM lots WHERE remaining_shares > 0 GROUP BY symbol ORDER BY symbol ASC"
            ).fetchall()
            return {str(r["symbol"]): int(r["total_shares"]) for r in rows}

    def get_eligible_ltcg_lots(self, symbol: str, as_of_date: date) -> tuple[TaxLot, ...]:
        """Return open LTCG-eligible lots (>12m; excludes DEBT_50AA and NONE)."""
        as_of_dt = validate_exact_date(as_of_date, "as_of_date")
        canonical_sym = normalize_symbol(symbol)
        spec = get_instrument(canonical_sym)
        if spec.tax_category in {TaxCategory.DEBT_50AA, TaxCategory.NONE}:
            return ()

        with self._read_tx():
            rows = self._conn.execute(
                "SELECT id, symbol, acquired_date, original_shares, remaining_shares, "
                "unit_cost, tax_category "
                "FROM lots WHERE symbol = ? AND remaining_shares > 0 "
                "ORDER BY acquired_date ASC, id ASC",
                (canonical_sym,),
            ).fetchall()
            lots = [_row_to_lot(r) for r in rows]
        return tuple(
            lot
            for lot in lots
            if lot.tax_category not in {TaxCategory.DEBT_50AA, TaxCategory.NONE}
            and lot.acquired_date <= as_of_dt
            and is_long_term(lot.acquired_date, as_of_dt)
        )

    def get_fy_realized_records(self, financial_year: str) -> list[RealizedGainRecord]:
        """Return realized gain/loss rows recorded in the given Indian Financial Year."""
        fy = validate_financial_year(financial_year)
        with self._read_tx():
            rows = self._conn.execute(
                "SELECT sell_tx_id, lot_id, symbol, acquired_date, sold_date, shares_sold, "
                "buy_unit_cost, sell_unit_net_price, gross_gain, is_long_term, "
                "tax_category, financial_year "
                "FROM realized_gains WHERE financial_year = ? ORDER BY sold_date ASC, id ASC",
                (fy,),
            ).fetchall()
        return [
            RealizedGainRecord(
                sell_tx_id=int(r["sell_tx_id"]),
                lot_id=int(r["lot_id"]),
                symbol=str(r["symbol"]),
                acquired_date=date.fromisoformat(str(r["acquired_date"])),
                sold_date=date.fromisoformat(str(r["sold_date"])),
                shares_sold=int(r["shares_sold"]),
                buy_unit_cost=float(r["buy_unit_cost"]),
                sell_unit_net_price=float(r["sell_unit_net_price"]),
                gross_gain=float(r["gross_gain"]),
                is_long_term=bool(r["is_long_term"]),
                tax_category=TaxCategory(str(r["tax_category"])),
                financial_year=str(r["financial_year"]),
            )
            for r in rows
        ]

    def summarize_fy_taxes(
        self,
        financial_year: str,
        *,
        policy: TaxPolicy | None = None,
        external_ltcg_used: float = 0.0,
        prior_carry_forward_stcl: float = 0.0,
        prior_carry_forward_ltcl: float = 0.0,
    ) -> FyTaxSummary:
        """Compute FY tax liability from persisted realized_gains rows."""
        records = self.get_fy_realized_records(financial_year)
        return compute_fy_tax_summary(
            records,
            financial_year,
            policy=policy,
            external_ltcg_used=external_ltcg_used,
            prior_carry_forward_stcl=prior_carry_forward_stcl,
            prior_carry_forward_ltcl=prior_carry_forward_ltcl,
        )

    def get_portfolio_state(self) -> PortfolioState:
        """Return consistent snapshot of holdings, cash, open lots, and FY equity LTCG."""
        with self._read_tx():
            cash_balance = self._current_cash()
            lot_rows = self._conn.execute(
                "SELECT id, symbol, acquired_date, original_shares, remaining_shares, "
                "unit_cost, tax_category "
                "FROM lots WHERE remaining_shares > 0 ORDER BY acquired_date ASC, id ASC"
            ).fetchall()
            open_lots = tuple(_row_to_lot(r) for r in lot_rows)
            holdings: dict[str, int] = {}
            for lot in open_lots:
                holdings[lot.symbol] = holdings.get(lot.symbol, 0) + lot.remaining_shares

            ltcg_rows = self._conn.execute(
                "SELECT financial_year, SUM(gross_gain) AS total_gain "
                "FROM realized_gains "
                "WHERE tax_category = ? AND is_long_term = 1 "
                "GROUP BY financial_year",
                (TaxCategory.EQUITY_112A.value,),
            ).fetchall()
            fy_eq_ltcg = {
                str(r["financial_year"]): float(r["total_gain"]) for r in ltcg_rows
            }
        return PortfolioState(
            holdings=MappingProxyType(holdings),
            cash_balance=cash_balance,
            open_lots=open_lots,
            fy_realized_eq_ltcg=MappingProxyType(fy_eq_ltcg),
        )

    def _validate_harvest_plan(self, plan: HarvestPlan) -> list[HarvestLeg]:
        validate_financial_year(plan.financial_year)
        trig_dt = validate_exact_date(plan.trigger_date, "trigger_date")
        rebuy_dt = validate_exact_date(plan.rebuy_date, "rebuy_date")
        if rebuy_dt <= trig_dt:
            raise TaxValidationError(
                f"HarvestPlan rebuy_date ({rebuy_dt}) must be strictly "
                f"after trigger_date ({trig_dt})"
            )
        if not plan.legs:
            raise TaxValidationError("Cannot save empty HarvestPlan with no legs")

        sell_legs: dict[str, tuple[HarvestLeg, date, int, float, float]] = {}
        rebuy_legs: dict[str, tuple[HarvestLeg, date, int, float]] = {}
        for leg in plan.legs:
            sym = normalize_symbol(leg.symbol)
            spec = get_instrument(sym)
            if spec.tax_category != TaxCategory.EQUITY_112A:
                raise TaxValidationError(
                    f"Harvest plan symbol {sym} must have TaxCategory.EQUITY_112A"
                )
            sched_dt = validate_exact_date(leg.scheduled_date, "scheduled_date")
            shares = _validate_positive_int(leg.shares, "shares")
            limit_price = _validate_positive_finite(leg.limit_price, "limit_price")
            est_ltcg = _validate_non_negative_finite(leg.estimated_ltcg, "estimated_ltcg")
            if leg.action == "SELL":
                if sym in sell_legs:
                    raise TaxValidationError(f"Duplicate SELL harvest leg for {sym}")
                sell_legs[sym] = (leg, sched_dt, shares, limit_price, est_ltcg)
            elif leg.action == "REBUY":
                if sym in rebuy_legs:
                    raise TaxValidationError(f"Duplicate REBUY harvest leg for {sym}")
                rebuy_legs[sym] = (leg, sched_dt, shares, limit_price)
            else:
                raise TaxValidationError(f"Unsupported harvest leg action: {leg.action!r}")

        if not sell_legs or set(sell_legs) != set(rebuy_legs):
            raise TaxValidationError(
                "HarvestPlan SELL and REBUY legs must form exact matching symbol pairs"
            )

        validated_sells: list[HarvestLeg] = []
        for sym, (s_leg, s_dt, s_shares, s_limit, s_ltcg) in sell_legs.items():
            _, r_dt, r_shares, _ = rebuy_legs[sym]
            if s_shares != r_shares:
                raise TaxValidationError(
                    f"HarvestPlan shares mismatch for {sym}: SELL {s_shares} != REBUY {r_shares}"
                )
            if r_dt <= s_dt:
                raise TaxValidationError(
                    f"HarvestPlan REBUY date ({r_dt}) must be strictly after SELL date ({s_dt}) "
                    f"for {sym}"
                )
            validated_sells.append(
                HarvestLeg(
                    symbol=sym,
                    action="SELL",
                    scheduled_date=s_dt,
                    shares=s_shares,
                    limit_price=s_limit,
                    estimated_proceeds_or_cost=s_leg.estimated_proceeds_or_cost,
                    estimated_ltcg=s_ltcg,
                )
            )
        return validated_sells

    def save_harvest_plan(self, plan: HarvestPlan) -> list[int]:
        """Persist validated T+1 harvest SELL/REBUY symbol pairs into harvest_plans."""
        sell_legs = self._validate_harvest_plan(plan)
        created_ids: list[int] = []
        now_iso = _now_ist_iso()
        with self._atomic():
            for leg in sell_legs:
                cur = self._conn.execute(
                    "INSERT INTO harvest_plans "
                    "(financial_year, trigger_date, rebuy_date, symbol, shares, limit_price, "
                    "estimated_ltcg, status, sell_tx_id, rebuy_tx_id, created_at_ist) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'PLANNED', NULL, NULL, ?)",
                    (
                        plan.financial_year,
                        plan.trigger_date.isoformat(),
                        plan.rebuy_date.isoformat(),
                        leg.symbol,
                        leg.shares,
                        leg.limit_price,
                        leg.estimated_ltcg,
                        now_iso,
                    ),
                )
                created_ids.append(int(cur.lastrowid or 0))
        return created_ids

    def _apply_harvest_sold(self, clean_plan_id: int, clean_sell_id: int) -> None:
        plan_row = self._conn.execute(
            "SELECT id, financial_year, trigger_date, symbol, shares, status "
            "FROM harvest_plans WHERE id = ?",
            (clean_plan_id,),
        ).fetchone()
        if plan_row is None:
            raise TaxValidationError(f"Harvest plan #{clean_plan_id} not found")
        if str(plan_row["status"]) != "PLANNED":
            raise TaxValidationError(
                f"Harvest plan #{clean_plan_id} is in state '{plan_row['status']}', "
                "expected 'PLANNED'"
            )

        existing_link = self._conn.execute(
            "SELECT id FROM harvest_plans WHERE sell_tx_id = ?",
            (clean_sell_id,),
        ).fetchone()
        if existing_link is not None:
            raise TaxValidationError(
                f"SELL transaction #{clean_sell_id} is already linked to "
                f"harvest plan #{existing_link['id']}"
            )

        tx_row = self._conn.execute(
            "SELECT id, tx_date, tx_type, symbol, shares FROM transactions WHERE id = ?",
            (clean_sell_id,),
        ).fetchone()
        if tx_row is None:
            raise TaxValidationError(f"SELL transaction #{clean_sell_id} not found")
        if str(tx_row["tx_type"]) != "SELL":
            raise TaxValidationError(
                f"Transaction #{clean_sell_id} has type '{tx_row['tx_type']}', "
                "expected 'SELL'"
            )
        if str(tx_row["symbol"]) != str(plan_row["symbol"]):
            raise TaxValidationError(
                f"SELL transaction #{clean_sell_id} symbol '{tx_row['symbol']}' "
                f"does not match harvest plan symbol '{plan_row['symbol']}'"
            )
        if int(tx_row["shares"]) != int(plan_row["shares"]):
            raise TaxValidationError(
                f"SELL transaction #{clean_sell_id} shares ({tx_row['shares']}) "
                f"!= harvest plan shares ({plan_row['shares']})"
            )

        sell_dt = date.fromisoformat(str(tx_row["tx_date"]))
        trig_dt = date.fromisoformat(str(plan_row["trigger_date"]))
        if sell_dt < trig_dt:
            raise TaxValidationError(
                f"SELL transaction #{clean_sell_id} date ({sell_dt}) precedes "
                f"harvest trigger_date ({trig_dt})"
            )
        if indian_fy(sell_dt) != str(plan_row["financial_year"]):
            raise TaxValidationError(
                f"SELL transaction #{clean_sell_id} FY ({indian_fy(sell_dt)}) "
                f"does not match harvest plan FY ({plan_row['financial_year']})"
            )

        self._conn.execute(
            "UPDATE harvest_plans SET status = 'SOLD_AWAITING_REBUY', sell_tx_id = ? "
            "WHERE id = ? AND status = 'PLANNED'",
            (clean_sell_id, clean_plan_id),
        )

    def mark_harvest_sold(self, plan_id: int, sell_tx_id: int) -> None:
        """Transition a PLANNED harvest row to SOLD_AWAITING_REBUY after Day T sell."""
        clean_plan_id = _validate_positive_int(plan_id, "plan_id")
        clean_sell_id = _validate_positive_int(sell_tx_id, "sell_tx_id")
        with self._atomic():
            self._apply_harvest_sold(clean_plan_id, clean_sell_id)

    def _apply_harvest_completed(self, clean_plan_id: int, clean_rebuy_id: int) -> None:
        plan_row = self._conn.execute(
            "SELECT id, symbol, shares, status, sell_tx_id FROM harvest_plans WHERE id = ?",
            (clean_plan_id,),
        ).fetchone()
        if plan_row is None:
            raise TaxValidationError(f"Harvest plan #{clean_plan_id} not found")
        if str(plan_row["status"]) != "SOLD_AWAITING_REBUY":
            raise TaxValidationError(
                f"Harvest plan #{clean_plan_id} is in state '{plan_row['status']}', "
                "expected 'SOLD_AWAITING_REBUY'"
            )
        sell_tx_id = plan_row["sell_tx_id"]
        if sell_tx_id is None:
            raise TaxValidationError(
                f"Harvest plan #{clean_plan_id} missing linked sell_tx_id"
            )
        sell_row = self._conn.execute(
            "SELECT id, tx_date FROM transactions WHERE id = ?",
            (int(sell_tx_id),),
        ).fetchone()
        if sell_row is None:
            raise TaxValidationError(
                f"Linked SELL transaction #{sell_tx_id} missing for plan #{clean_plan_id}"
            )

        existing_rebuy = self._conn.execute(
            "SELECT id FROM harvest_plans WHERE rebuy_tx_id = ?",
            (clean_rebuy_id,),
        ).fetchone()
        if existing_rebuy is not None:
            raise TaxValidationError(
                f"REBUY transaction #{clean_rebuy_id} is already linked to "
                f"harvest plan #{existing_rebuy['id']}"
            )

        rebuy_row = self._conn.execute(
            "SELECT id, tx_type, symbol, shares, tx_date FROM transactions WHERE id = ?",
            (clean_rebuy_id,),
        ).fetchone()
        if rebuy_row is None:
            raise TaxValidationError(f"REBUY transaction #{clean_rebuy_id} not found")
        if int(rebuy_row["id"]) == int(sell_tx_id):
            raise TaxValidationError("REBUY transaction cannot equal SELL transaction")
        if str(rebuy_row["tx_type"]) != "BUY":
            raise TaxValidationError(
                f"Transaction #{clean_rebuy_id} has type '{rebuy_row['tx_type']}', "
                "expected 'BUY'"
            )
        if str(rebuy_row["symbol"]) != str(plan_row["symbol"]):
            raise TaxValidationError(
                f"REBUY transaction #{clean_rebuy_id} symbol '{rebuy_row['symbol']}' "
                f"does not match harvest plan symbol '{plan_row['symbol']}'"
            )
        if int(rebuy_row["shares"]) != int(plan_row["shares"]):
            raise TaxValidationError(
                f"REBUY transaction #{clean_rebuy_id} shares ({rebuy_row['shares']}) "
                f"!= harvest plan shares ({plan_row['shares']})"
            )

        sell_dt = date.fromisoformat(str(sell_row["tx_date"]))
        rebuy_dt = date.fromisoformat(str(rebuy_row["tx_date"]))
        if rebuy_dt <= sell_dt:
            raise TaxValidationError(
                f"REBUY date ({rebuy_dt}) must be strictly after SELL date ({sell_dt})"
            )

        self._conn.execute(
            "UPDATE harvest_plans SET status = 'COMPLETED', rebuy_tx_id = ? "
            "WHERE id = ? AND status = 'SOLD_AWAITING_REBUY'",
            (clean_rebuy_id, clean_plan_id),
        )

    def mark_harvest_completed(self, plan_id: int, rebuy_tx_id: int) -> None:
        """Transition SOLD_AWAITING_REBUY harvest row to COMPLETED after Day T+1 rebuy."""
        clean_plan_id = _validate_positive_int(plan_id, "plan_id")
        clean_rebuy_id = _validate_positive_int(rebuy_tx_id, "rebuy_tx_id")
        with self._atomic():
            self._apply_harvest_completed(clean_plan_id, clean_rebuy_id)

    def cancel_harvest_plan(self, plan_id: int) -> None:
        """Cancel a PLANNED or SOLD_AWAITING_REBUY harvest plan row cleanly."""
        clean_plan_id = _validate_positive_int(plan_id, "plan_id")
        with self._atomic():
            plan_row = self._conn.execute(
                "SELECT id, status FROM harvest_plans WHERE id = ?",
                (clean_plan_id,),
            ).fetchone()
            if plan_row is None:
                raise TaxValidationError(f"Harvest plan #{clean_plan_id} not found")
            if str(plan_row["status"]) not in {"PLANNED", "SOLD_AWAITING_REBUY"}:
                raise TaxValidationError(
                    f"Harvest plan #{clean_plan_id} in state '{plan_row['status']}' "
                    "cannot be cancelled"
                )
            self._conn.execute(
                "UPDATE harvest_plans SET status = 'CANCELLED' WHERE id = ?",
                (clean_plan_id,),
            )

    def list_harvest_plans(self, status: str | None = None) -> list[dict[str, object]]:
        """List persisted T+1 harvest plan records, optionally filtered by status."""
        with self._read_tx():
            if status is not None:
                if status not in _HARVEST_STATUSES:
                    raise TaxValidationError(f"Invalid harvest plan status: {status!r}")
                rows = self._conn.execute(
                    "SELECT * FROM harvest_plans WHERE status = ? ORDER BY id ASC",
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM harvest_plans ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]
