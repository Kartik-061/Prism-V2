"""Dependency injection context, DB path resolution, models, and secret redaction."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from prism_v2.market_data.angel_one import AngelOneQuoteClient
from prism_v2.market_data.contracts import IST, INavSnapshot, QuoteSnapshot
from prism_v2.market_data.inav import Mon100InavClient
from prism_v2.rebalancer.contracts import RebalancePlan
from prism_v2.tax_ledger.contracts import FyTaxSummary, HarvestPlan, RealizedGainRecord
from prism_v2.tax_ledger.sqlite_store import SqliteTaxLedger

DEFAULT_LIVE_DB_RELATIVE = Path("data") / "live" / "prism_ledger.db"

_ENV_SECRET_KEYS: tuple[str, ...] = (
    "ANGEL_API_KEY",
    "ANGEL_CLIENT_CODE",
    "ANGEL_PIN",
    "ANGEL_TOTP_KEY",
)
_JWT_PATTERN = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])"
)
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9+/=._-]+")
_SECRET_KEY_NAMES = (
    r"api_key|apikey|ANGEL_API_KEY|ANGEL_TOTP_KEY|ANGEL_PIN|ANGEL_CLIENT_CODE|"
    r"password|pin|totp|totp_key|totp_secret|jwtToken|refreshToken|"
    r"feedToken|client_code|clientcode|X-PrivateKey|Authorization"
)
_KV_QUOTED_PATTERN = re.compile(
    rf"""(?i)(["']?(?:{_SECRET_KEY_NAMES})["']?\s*[:=]\s*)(["'])([^"']+)\2"""
)
_KV_BARE_PATTERN = re.compile(
    rf"""(?i)(\b(?:{_SECRET_KEY_NAMES})\s*=\s*)([^\s,;'"}}]+)"""
)


class QuoteClientProtocol(Protocol):
    """Minimal read-only quote client protocol expected by handoff-cli."""

    def get_all_quotes(
        self,
        symbols: Sequence[str] | None = None,
        *,
        include_depth: bool = True,
    ) -> dict[str, QuoteSnapshot]: ...


class InavClientProtocol(Protocol):
    """Minimal MON100 iNAV client protocol expected by handoff-cli."""

    def fetch_inav(self, manual_override: float | None = None) -> INavSnapshot: ...


def resolve_db_path(
    db_path: Path | str | None,
    *,
    project_root: Path | None = None,
) -> Path | str:
    """Resolve ledger path cleanly; defaults to gitignored data/live/prism_ledger.db."""
    if db_path is None:
        root = Path(__file__).resolve().parents[3] if project_root is None else project_root
        return root / DEFAULT_LIVE_DB_RELATIVE
    if isinstance(db_path, str):
        clean = db_path.strip()
        if not clean:
            raise ValueError("db_path cannot be empty whitespace")
        if clean == ":memory:":
            return ":memory:"
        resolved = Path(clean)
    else:
        resolved = db_path
    if resolved.is_symlink():
        raise ValueError(f"Refusing symlink ledger db_path: {resolved}")
    return resolved


def _default_quote_factory(
    config_path: Path | None, allow_sibling_config: bool
) -> QuoteClientProtocol:
    return AngelOneQuoteClient(
        config_path=config_path,
        allow_sibling_config=allow_sibling_config,
    )


def _default_inav_factory() -> InavClientProtocol:
    return Mon100InavClient()


def _default_ledger_factory(path: Path | str) -> SqliteTaxLedger:
    return SqliteTaxLedger(path)


def _default_today() -> date:
    return datetime.now(IST).date()


@dataclass(frozen=True, slots=True)
class CliProviders:
    """Injectable external provider factories for deterministic offline CLI testing."""

    quote_client_factory: Callable[[Path | None, bool], QuoteClientProtocol] = (
        _default_quote_factory
    )
    inav_client_factory: Callable[[], InavClientProtocol] = _default_inav_factory
    ledger_factory: Callable[[Path | str], SqliteTaxLedger] = _default_ledger_factory
    today_fn: Callable[[], date] = _default_today
    redact_secrets: tuple[str, ...] = ()


class HandoffError(Exception):
    """Structured CLI error carrying deterministic process exit code and redacted text."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = 1,
        banner: str | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.banner = banner


@dataclass(frozen=True, slots=True)
class DepositResult:
    """Outcome of recording a cash deposit into SQLite."""

    tx_id: int
    tx_date: date
    amount: float
    cash_balance_after: float
    db_path: Path | str


@dataclass(frozen=True, slots=True)
class ImportLotsResult:
    """Outcome of importing Demat CSV lots into SQLite."""

    imported_count: int
    as_of_date: date
    cash_balance: float
    holdings: Mapping[str, int]
    db_path: Path | str

    def __post_init__(self) -> None:
        if not isinstance(self.holdings, MappingProxyType):
            object.__setattr__(self, "holdings", MappingProxyType(dict(self.holdings)))


@dataclass(frozen=True, slots=True)
class RecordFillResult:
    """Outcome of atomically recording optional deposit + BUY/SELL + harvest transition."""

    tx_id: int
    side: str
    symbol: str
    shares: int
    fill_price: float
    statutory_cost: float
    cash_balance_after: float
    realized_gains: tuple[RealizedGainRecord, ...]
    harvest_plan_id: int | None
    harvest_status: str | None
    db_path: Path | str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StatusResult:
    """Portfolio holdings, LTCG/STCG share buckets, open harvest reminders, and FY tax."""

    as_of_date: date
    db_path: Path | str
    cash_balance: float
    holdings: Mapping[str, int]
    ltcg_shares_by_symbol: Mapping[str, int]
    stcg_shares_by_symbol: Mapping[str, int]
    cost_basis_by_symbol: Mapping[str, float]
    pending_harvest_rebuys: tuple[dict[str, object], ...]
    fy_summary: FyTaxSummary
    sec112a_headroom_remaining: float
    target_weights: Mapping[str, float]
    quotes: Mapping[str, QuoteSnapshot] = field(default_factory=dict)
    current_weights: Mapping[str, float] = field(default_factory=dict)
    drift_by_symbol: Mapping[str, float] = field(default_factory=dict)
    verification_banner: str | None = None

    def __post_init__(self) -> None:
        for attr in (
            "holdings",
            "ltcg_shares_by_symbol",
            "stcg_shares_by_symbol",
            "cost_basis_by_symbol",
            "target_weights",
            "quotes",
            "current_weights",
            "drift_by_symbol",
        ):
            val = getattr(self, attr)
            if not isinstance(val, MappingProxyType):
                object.__setattr__(self, attr, MappingProxyType(dict(val)))


@dataclass(frozen=True, slots=True)
class TicketResult:
    """Verification banner plus deterministic manual CNC LIMIT buy/trim tickets."""

    plan: RebalancePlan
    quotes: Mapping[str, QuoteSnapshot]
    mon100_inav: INavSnapshot
    verification_banner: str
    mon100_blocked: bool
    db_path: Path | str

    def __post_init__(self) -> None:
        if not isinstance(self.quotes, MappingProxyType):
            object.__setattr__(self, "quotes", MappingProxyType(dict(self.quotes)))


@dataclass(frozen=True, slots=True)
class HarvestResult:
    """March Sec 112A harvest plan alongside pending T+1 rebuys and verification banner."""

    plan: HarvestPlan
    quotes: Mapping[str, QuoteSnapshot]
    verification_banner: str
    pending_harvest_rebuys: tuple[dict[str, object], ...]
    saved_plan_ids: tuple[int, ...]
    db_path: Path | str

    def __post_init__(self) -> None:
        if not isinstance(self.quotes, MappingProxyType):
            object.__setattr__(self, "quotes", MappingProxyType(dict(self.quotes)))


_SECRET_FILE_KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "angel_api_key",
        "client_code",
        "clientcode",
        "angel_client_code",
        "pin",
        "angel_pin",
        "password",
        "totp_key",
        "totp_secret",
        "totp",
        "angel_totp_key",
        "refreshtoken",
        "refresh_token",
        "feedtoken",
        "feed_token",
        "jwttoken",
        "jwt_token",
    }
)


def extract_config_file_secrets(
    config_path: Path | None,
    allow_sibling_config: bool,
    project_root: Path | None = None,
) -> tuple[str, ...]:
    """Best-effort extraction of broker file secrets so pre-init exceptions redact cleanly."""
    root = Path(__file__).resolve().parents[3] if project_root is None else project_root
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(config_path)
    else:
        candidates.extend(
            [
                root / "config" / "broker_angel_one.json",
                root / "config" / "angel_one_config.json",
            ]
        )
        if allow_sibling_config:
            parent = root.parent
            candidates.extend(
                [
                    parent / "Prism-Terminal" / "config" / "angel_one_config.json",
                    parent / "Prism-Terminal" / "config" / "broker_angel_one.json",
                    parent / "Sector-Terminal" / "config" / "angel_one_config.json",
                    parent / "Sector-Terminal" / "config" / "broker_angel_one.json",
                    parent / "Omni-Terminal" / "config" / "angel_one_config.json",
                    parent / "Omni-Terminal" / "config" / "broker_angel_one.json",
                ]
            )

    collected: list[str] = []
    for path in candidates:
        if not path.is_file() or path.is_symlink():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                if str(k).strip().lower() not in _SECRET_FILE_KEY_NAMES:
                    continue
                if isinstance(v, bool):
                    continue
                if isinstance(v, (str, int)):
                    clean = str(v).strip()
                    if len(clean) >= 2:
                        collected.append(clean)
    return tuple(dict.fromkeys(collected))


def collect_sensitive_values(
    providers: CliProviders,
    quote_client: object | None = None,
) -> tuple[str, ...]:
    """Gather known credential substrings for defensive redaction from CLI errors."""
    values: list[str] = list(providers.redact_secrets)
    for key in _ENV_SECRET_KEYS:
        env_val = os.environ.get(key)
        if env_val:
            values.append(env_val)
    if quote_client is not None:
        creds = getattr(quote_client, "credentials", None)
        if creds is not None:
            for attr in ("api_key", "client_code", "pin", "totp_key"):
                val = getattr(creds, attr, None)
                if isinstance(val, str) and val:
                    values.append(val)
        for token_attr in ("auth_token", "feed_token"):
            tok = getattr(quote_client, token_attr, None)
            if isinstance(tok, str) and tok:
                values.append(tok)
                if tok.lower().startswith("bearer "):
                    bare = tok.split(None, 1)[1].strip()
                    if bare:
                        values.append(bare)
    return tuple(dict.fromkeys(v for v in values if len(v) >= 2))


def format_safe_error(exc: BaseException | str, secrets: Sequence[str] = ()) -> str:
    """Format an error string with JWTs, Bearer tokens, and secret values redacted."""
    text = exc if isinstance(exc, str) else str(exc)
    cleaned = _JWT_PATTERN.sub("[REDACTED]", text)
    cleaned = _BEARER_PATTERN.sub("Bearer [REDACTED]", cleaned)
    cleaned = _KV_QUOTED_PATTERN.sub(r"\1\2[REDACTED]\2", cleaned)
    cleaned = _KV_BARE_PATTERN.sub(r"\1[REDACTED]", cleaned)
    for secret in sorted(set(secrets), key=len, reverse=True):
        if len(secret) >= 2:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned
