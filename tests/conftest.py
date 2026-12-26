"""Shared pytest fixtures enforcing filesystem and network isolation."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_broker_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent accidental inheritance of live Angel One env vars during tests."""
    for var in (
        "ANGEL_API_KEY",
        "ANGEL_CLIENT_CODE",
        "ANGEL_PIN",
        "ANGEL_TOTP_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
