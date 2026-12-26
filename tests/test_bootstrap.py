"""Smoke test verifying package bootstrap and CONSTRAINTS baseline."""

from __future__ import annotations

import prism_v2


def test_package_version_is_non_empty() -> None:
    assert prism_v2.__version__ == "0.1.0"
