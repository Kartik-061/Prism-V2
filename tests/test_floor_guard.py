"""Tests for scripts/floor_guard.py covering unborn HEAD, floor rules, and secret redaction."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

FLOOR_GUARD = Path(__file__).resolve().parent.parent / "scripts" / "floor_guard.py"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _run_guard(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(FLOOR_GUARD)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_floor_guard_handles_unborn_head_clean(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "mod.py").write_text("VALUE = 42\n", encoding="utf-8")

    res = _run_guard(tmp_path)
    assert res.returncode == 0
    assert "clean" in res.stdout


def test_floor_guard_rejects_suppressions_and_stubs_on_unborn_head(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    (tmp_path / "src").mkdir()
    bad_comment = "# " + "noqa"
    bad_stub = "raise NotImplemented" + "Error"
    (tmp_path / "src" / "bad.py").write_text(
        f"x = 1  {bad_comment}\n" + f"def f() -> None:\n    {bad_stub}\n",
        encoding="utf-8",
    )

    res = _run_guard(tmp_path)
    assert res.returncode == 1
    assert "silenced-checker" in res.stderr
    assert "unfinished-work" in res.stderr


def test_floor_guard_redacts_secret_values(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    (tmp_path / "src").mkdir()
    dummy_secret = "SUPER_SECRET_KEY_123456"
    (tmp_path / "src" / "leak.py").write_text(
        f'ANGEL_API_KEY = "{dummy_secret}"\n',
        encoding="utf-8",
    )

    res = _run_guard(tmp_path)
    assert res.returncode == 1
    assert "secret-in-source" in res.stderr
    assert dummy_secret not in res.stdout
    assert dummy_secret not in res.stderr


def test_floor_guard_catches_weakened_constraints_and_deleted_assertions(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test User")
    (tmp_path / "tests").mkdir()
    (tmp_path / "CONSTRAINTS.md").write_text(
        "| Coverage | Changed lines >= 80% | pytest | task end |\n"
        "| Lint | Zero errors or warnings | ruff | edit |\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_a.py").write_text(
        "def test_ok() -> None:\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "init")

    (tmp_path / "CONSTRAINTS.md").write_text(
        "| Coverage | Changed lines >= 50% | pytest | task end |\n"
        "| Lint | Warnings allowed | ruff | edit |\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_a.py").write_text(
        "def test_ok() -> None:\n    pass\n",
        encoding="utf-8",
    )

    res = _run_guard(tmp_path)
    assert res.returncode == 1
    assert "threshold-loosened" in res.stderr
    assert "rule-weakened" in res.stderr
    assert "assertion-removed" in res.stderr


def test_floor_guard_catches_multiline_except_ruff_noqa_jwt_pin_and_scripts_mutation(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init")
    (tmp_path / "scripts").mkdir()
    ruff_noqa = "# ruff: " + "noqa: E501"
    mypy_ignore = "# mypy: " + "ignore-errors"
    (tmp_path / "scripts" / "helper.py").write_text(
        f"{mypy_ignore}\n"
        f"x = 1  {ruff_noqa}\n"
        "try:\n"
        "    y = 1\n"
        "except Exception:\n"
        "    pass\n"
        "def bad() -> None:\n"
        "    placeOrder()\n",
        encoding="utf-8",
    )
    (tmp_path / "scripts" / "leak2.py").write_text(
        'pin = "0123"\n'
        'jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456"\n',
        encoding="utf-8",
    )
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "my_angel_secrets.json").write_text("{}", encoding="utf-8")

    res = _run_guard(tmp_path)
    assert res.returncode == 1
    assert "silenced-checker" in res.stderr
    assert "unfinished-work" in res.stderr
    assert "broker-mutation-disallowed" in res.stderr
    assert "secret-in-source" in res.stderr
    assert "forbidden-secret-file" in res.stderr
    assert "0123" not in res.stderr
    assert "abcDEF123456" not in res.stderr
