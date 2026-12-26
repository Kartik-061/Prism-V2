#!/usr/bin/env python3
"""Diff-scoped enforcement of the CONSTRAINTS.md floor for Prism-V2.

Usage:
    python scripts/floor_guard.py [--base <git-ref>]

Exit codes:
    0: Clean
    1: One or more floor violations detected
    2: Guard could not execute (not a git repo, git failure, etc.)
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# Construct forbidden marker patterns dynamically so this guard never self-matches on unborn HEAD.
SUPPRESSION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"#\s*(?:ruff:\s*)?" + "noqa"),
    re.compile(r"#\s*type:\s*" + "ignore"),
    re.compile(r"#\s*mypy:\s*ignore-" + "errors"),
    re.compile(r"#\s*pragma:\s*no\s+" + "cover"),
    re.compile(r"@ts-" + "ignore"),
    re.compile(r"@ts-" + "nocheck"),
    re.compile(r"eslint-" + "disable"),
    re.compile(r"biome-" + "ignore"),
    re.compile(r"nosem" + "grep"),
    re.compile(r"gitleaks:" + "allow"),
)

STUB_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\braise\s+NotImplemented" + r"Error\b"),
    re.compile(r"\b(?:TO" + r"DO|FIX" + r"ME)\b"),
    re.compile(r"except(?:\s+[^:]+)?:\s*(?:pass|\.\.\.)\s*$"),
)

SKIP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"\bpytest\.(?:skip|xfail)\("),
    re.compile(r"@unittest\.skip(?:If|Unless)?\b"),
)

BROKER_MUTATION_PATTERN = re.compile(
    r"\b(?:"
    + "|".join(
        (
            "place" + "Order",
            "place" + "Order" + "FullResponse",
            "modify" + "Order",
            "cancel" + "Order",
            "gtt" + "Create" + "Rule",
            "gtt" + "Modify" + "Rule",
            "gtt" + "Cancel" + "Rule",
        )
    )
    + r")\b"
)

SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"""["']?(?:ANGEL_API_KEY|ANGEL_TOTP_KEY|ANGEL_CLIENT_CODE|api_key|apikey|"""
        r"""totp_key|totp_secret|jwtToken|refreshToken|feedToken|client_code|"""
        r"""clientcode|X-PrivateKey|password)["']?\s*[:=]\s*"""
        r"""["'][A-Za-z0-9+/=_.-]{6,}["']""",
        re.IGNORECASE,
    ),
    re.compile(
        r"""["']?(?:ANGEL_PIN|\bpin\b)["']?\s*[:=]\s*["'][0-9]{4,}["']""",
        re.IGNORECASE,
    ),
    re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}(?![A-Za-z0-9_-])"
    ),
    re.compile(r"\bBearer\s+[A-Za-z0-9+/=._-]{10,}"),
)

FORBIDDEN_FILENAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)\.env(\.|$)"),
    re.compile(r"broker.*\.json$", re.IGNORECASE),
    re.compile(r"angel.*\.json$", re.IGNORECASE),
    re.compile(r"credentials", re.IGNORECASE),
    re.compile(r"token.*\.txt$", re.IGNORECASE),
    re.compile(r"\.(db|sqlite|sqlite3)$", re.IGNORECASE),
)

MIN_BEFORE = re.compile(r"(>=|>|≥|at least|minimum|\bmin\b|no less than|not fall|not drop)\s*$")
MAX_BEFORE = re.compile(
    r"(<=|<|≤|at most|maximum|\bmax\b|no more than|under|below|not grow|not exceed)\s*$"
)
MIN_AFTER = re.compile(r"^\s*\S*\s*(?:\|\s*)?(or more|or higher|must not fall|must not drop)")
MAX_AFTER = re.compile(r"^\s*\S*\s*(?:\|\s*)?(or less|or lower|must not grow|must not exceed)")


@dataclass(frozen=True, slots=True)
class DiffLine:
    """Single added or removed diff line."""

    file: str
    line_no: int
    text: str


@dataclass(frozen=True, slots=True)
class Finding:
    """Recorded floor violation."""

    rule: str
    file: str
    location: str
    detail: str


def _run_git(args: list[str]) -> str | None:
    """Execute git and return stdout, or None on fatal failure."""
    proc = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode == 0:
        return proc.stdout
    return None


def _unquote_git_path(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = bytes(cleaned[1:-1], "utf-8").decode("unicode_escape")
    return re.sub(r"^[ab]/", "", cleaned).replace("\\", "/")


def _is_python_file(rel_path: str) -> bool:
    return rel_path.endswith(".py")


def _is_test_file(rel_path: str) -> bool:
    name = Path(rel_path).name
    return rel_path.startswith("tests/") and (name.startswith("test_") or name.endswith("_test.py"))


def _is_constraints(rel_path: str) -> bool:
    return rel_path == "CONSTRAINTS.md"


def _rule_key(text: str) -> str | None:
    stripped = text.strip()
    if (
        stripped.startswith("|")
        and not stripped.startswith("|---")
        and not stripped.startswith("| *(")
    ):
        cells = [cell.strip() for cell in stripped.split("|") if cell.strip()]
        if cells and cells[0] not in {"Dimension", "Metric", "ID"}:
            return cells[0]
        return None
    if re.match(r"^[-*] ", stripped):
        return stripped[2:].split(":")[0].strip()
    return None


def _extract_thresholds(text: str) -> list[tuple[float, str | None]]:
    out: list[tuple[float, str | None]] = []
    for match in re.finditer(r"\d+(?:\.\d+)?", text):
        before = text[max(0, match.start() - 24) : match.start()].lower()
        after = text[match.end() : match.end() + 40].lower()
        direction: str | None
        if MIN_BEFORE.search(before) or MIN_AFTER.search(after):
            direction = "min"
        elif MAX_BEFORE.search(before) or MAX_AFTER.search(after):
            direction = "max"
        else:
            direction = None
        out.append((float(match.group(0)), direction))
    return out


def _collect_unborn_head() -> tuple[list[DiffLine], list[DiffLine], list[str], list[str]]:
    """Collect working-tree non-ignored files when HEAD does not exist yet."""
    files_raw = _run_git(["ls-files", "--cached", "--others", "--exclude-standard"])
    if files_raw is None:
        raise RuntimeError("Could not enumerate files on unborn HEAD")

    added: list[DiffLine] = []
    all_files = [_unquote_git_path(line) for line in files_raw.splitlines() if line.strip()]
    for rel in all_files:
        path = Path(rel)
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for idx, line in enumerate(content.splitlines(), start=1):
            added.append(DiffLine(file=rel, line_no=idx, text=line))
    return added, [], [], all_files


def _parse_unified_diff(diff_text: str) -> tuple[list[DiffLine], list[DiffLine], list[str]]:
    added: list[DiffLine] = []
    removed: list[DiffLine] = []
    deleted: list[str] = []

    current_file = ""
    old_file = ""
    in_header = False
    add_line = 0
    rem_line = 0

    for line in diff_text.splitlines():
        if line.startswith("diff "):
            in_header = True
            continue
        if line.startswith("@@"):
            in_header = False
            m = re.search(r"-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?", line)
            rem_line = int(m.group(1)) if m else 1
            add_line = int(m.group(2)) if m else 1
            continue
        if in_header:
            if line.startswith("--- "):
                old_file = _unquote_git_path(line[4:])
            elif line.startswith("+++ "):
                raw_new = line[4:].strip()
                if raw_new == "/dev/null":
                    current_file = old_file
                    deleted.append(old_file)
                else:
                    current_file = _unquote_git_path(raw_new)
            continue
        if line.startswith("+"):
            added.append(DiffLine(file=current_file, line_no=add_line, text=line[1:]))
            add_line += 1
        elif line.startswith("-"):
            removed.append(DiffLine(file=current_file, line_no=rem_line, text=line[1:]))
            rem_line += 1

    return added, removed, deleted


def _collect_diff_against_ref(
    base_ref: str,
) -> tuple[list[DiffLine], list[DiffLine], list[str], list[str]]:
    tracked_diff = _run_git(["diff", "--unified=0", base_ref, "--"])
    if tracked_diff is None:
        raise RuntimeError(f"Failed to diff against {base_ref}")
    added, removed, deleted = _parse_unified_diff(tracked_diff)

    untracked_raw = _run_git(["ls-files", "--others", "--exclude-standard"])
    if untracked_raw is None:
        raise RuntimeError("Failed to list untracked files")

    untracked_files = [
        _unquote_git_path(line) for line in untracked_raw.splitlines() if line.strip()
    ]
    for rel in untracked_files:
        path = Path(rel)
        if not path.is_file():
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        for idx, text in enumerate(content.splitlines(), start=1):
            added.append(DiffLine(file=rel, line_no=idx, text=text))

    all_files_raw = _run_git(["ls-files", "--cached", "--others", "--exclude-standard"])
    all_files = (
        [_unquote_git_path(line) for line in all_files_raw.splitlines() if line.strip()]
        if all_files_raw is not None
        else untracked_files
    )
    return added, removed, deleted, all_files


def _check_python_ast_empty_excepts(
    rel_paths: list[str],
    added_lines_by_file: dict[str, set[int]],
    findings: list[Finding],
) -> None:
    """Catch multi-line empty except: pass / except: ... handlers on modified/added Python files."""
    for rel in rel_paths:
        if not _is_python_file(rel) or _is_test_file(rel):
            continue
        if rel not in added_lines_by_file:
            continue
        path = Path(rel)
        if not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel)
        except SyntaxError:
            continue
        touched_lines = added_lines_by_file[rel]
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if node.lineno not in touched_lines and (
                not node.body or node.body[0].lineno not in touched_lines
            ):
                continue
            if len(node.body) == 1:
                stmt = node.body[0]
                is_pass = isinstance(stmt, ast.Pass)
                is_ellipsis = (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant)
                    and stmt.value.value is Ellipsis
                )
                if is_pass or is_ellipsis:
                    findings.append(
                        Finding(
                            "unfinished-work",
                            rel,
                            f"L{node.lineno}",
                            "empty except stub (pass/...)",
                        )
                    )


def _is_exception_table_row(text: str) -> bool:
    stripped = text.strip()
    if not stripped.startswith("|") or stripped.startswith("|---") or stripped.startswith("| *("):
        return False
    cells = [c.strip() for c in stripped.split("|") if c.strip()]
    if len(cells) < 5 or cells[0] == "ID":
        return False
    # Exception rows carry an ID + Rule + Path + Reason + Owner + Expires (6 columns).
    return len(cells) >= 6


def _check_constraints_diff(
    added: list[DiffLine],
    removed: list[DiffLine],
    findings: list[Finding],
) -> None:
    removed_rules = [
        line for line in removed if _is_constraints(line.file) and _rule_key(line.text)
    ]
    added_rules = [
        line for line in added if _is_constraints(line.file) and _rule_key(line.text)
    ]

    for rem in removed_rules:
        key = _rule_key(rem.text)
        if _is_exception_table_row(rem.text):
            continue
        match = next((a for a in added_rules if _rule_key(a.text) == key), None)
        if match is None:
            findings.append(
                Finding("rule-removed", rem.file, f"L{rem.line_no}", rem.text.strip()[:100])
            )
            continue

        before = _extract_thresholds(rem.text)
        after = _extract_thresholds(match.text)
        if not before:
            if rem.text.strip() != match.text.strip():
                findings.append(
                    Finding(
                        "rule-weakened",
                        match.file,
                        f"L{match.line_no}",
                        f"{rem.text.strip()[:50]} -> {match.text.strip()[:50]}",
                    )
                )
            continue

        verdict: str | None = None
        for direction in ("min", "max", None):
            was = [n for n, d in before if d == direction]
            now = [n for n, d in after if d == direction]
            for idx, b_val in enumerate(was):
                if verdict is not None:
                    break
                if idx >= len(now):
                    verdict = "threshold-removed"
                    break
                n_val = now[idx]
                if n_val == b_val:
                    continue
                if direction == "min" and n_val < b_val:
                    verdict = "threshold-loosened"
                elif direction == "max" and n_val > b_val:
                    verdict = "threshold-loosened"
                elif direction is None:
                    verdict = "threshold-changed"
        if verdict is not None:
            findings.append(
                Finding(
                    verdict,
                    match.file,
                    f"L{match.line_no}",
                    f"{rem.text.strip()[:60]} -> {match.text.strip()[:60]}",
                )
            )
            continue

        rem_prose = re.sub(r"\d+(?:\.\d+)?%?", "<N>", rem.text).strip()
        add_prose = re.sub(r"\d+(?:\.\d+)?%?", "<N>", match.text).strip()
        if rem_prose != add_prose:
            findings.append(
                Finding(
                    "rule-weakened",
                    match.file,
                    f"L{match.line_no}",
                    f"{rem.text.strip()[:50]} -> {match.text.strip()[:50]}",
                )
            )


def run_floor_guard(base_ref: str | None = None) -> int:
    """Run all floor checks and return 0 (clean), 1 (violations), or 2 (error)."""
    top = _run_git(["rev-parse", "--show-toplevel"])
    if not top or not top.strip():
        print("floor-guard: not inside a git work tree", file=sys.stderr)
        return 2
    os.chdir(top.strip())

    has_head = _run_git(["rev-parse", "--verify", "HEAD"]) is not None
    try:
        if not has_head:
            added, removed, deleted, all_files = _collect_unborn_head()
        else:
            target = base_ref
            if target is None:
                target = "HEAD"
            else:
                mb = _run_git(["merge-base", target, "HEAD"])
                if not mb or not mb.strip():
                    print(f"floor-guard: no merge base against {target}", file=sys.stderr)
                    return 2
                target = mb.strip()
            added, removed, deleted, all_files = _collect_diff_against_ref(target)
    except RuntimeError as exc:
        print(f"floor-guard: {exc}", file=sys.stderr)
        return 2

    findings: list[Finding] = []
    added_lines_by_file: dict[str, set[int]] = {}

    for rel in all_files:
        for pat in FORBIDDEN_FILENAME_PATTERNS:
            if pat.search(rel):
                findings.append(
                    Finding("forbidden-secret-file", rel, "file", "sensitive file matched")
                )
                break

    for item in added:
        added_lines_by_file.setdefault(item.file, set()).add(item.line_no)

        if _is_constraints(item.file) and _is_exception_table_row(item.text):
            findings.append(
                Finding("new-exception", item.file, f"L{item.line_no}", item.text.strip()[:100])
            )
            continue

        if _is_python_file(item.file):
            for pat in SUPPRESSION_PATTERNS:
                if pat.search(item.text):
                    findings.append(
                        Finding(
                            "silenced-checker",
                            item.file,
                            f"L{item.line_no}",
                            item.text.strip()[:100],
                        )
                    )
                    break
            for pat in STUB_PATTERNS:
                if pat.search(item.text):
                    findings.append(
                        Finding(
                            "unfinished-work",
                            item.file,
                            f"L{item.line_no}",
                            item.text.strip()[:100],
                        )
                    )
                    break
            for pat in SKIP_PATTERNS:
                if pat.search(item.text):
                    findings.append(
                        Finding(
                            "test-made-easier",
                            item.file,
                            f"L{item.line_no}",
                            item.text.strip()[:100],
                        )
                    )
                    break
            if not _is_test_file(item.file) and BROKER_MUTATION_PATTERN.search(item.text):
                findings.append(
                    Finding(
                        "broker-mutation-disallowed",
                        item.file,
                        f"L{item.line_no}",
                        item.text.strip()[:100],
                    )
                )

        if not _is_test_file(item.file):
            for pat in SECRET_VALUE_PATTERNS:
                if pat.search(item.text):
                    findings.append(
                        Finding(
                            "secret-in-source",
                            item.file,
                            f"L{item.line_no}",
                            f"matched {pat.pattern[:32]}... [REDACTED]",
                        )
                    )
                    break

    _check_python_ast_empty_excepts(all_files, added_lines_by_file, findings)

    for deleted_file in deleted:
        if _is_test_file(deleted_file):
            findings.append(Finding("test-deleted", deleted_file, "file", "test file deleted"))

    for rem in removed:
        if (
            _is_test_file(rem.file)
            and rem.file not in deleted
            and re.search(r"\bassert\b", rem.text)
        ):
            findings.append(
                Finding("assertion-removed", rem.file, f"L{rem.line_no}", rem.text.strip()[:100])
            )

    if has_head:
        _check_constraints_diff(added, removed, findings)

    if not findings:
        print("floor-guard: clean")
        return 0

    print(f"floor-guard: {len(findings)} floor violation(s):", file=sys.stderr)
    for finding in findings:
        print(
            f"  [{finding.rule}] {finding.file}:{finding.location}: {finding.detail}",
            file=sys.stderr,
        )
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Prism-V2 CONSTRAINTS.md floor guard")
    parser.add_argument("--base", default=None, help="Optional base git ref to compare against")
    args = parser.parse_args()
    return run_floor_guard(args.base)


if __name__ == "__main__":
    raise SystemExit(main())
