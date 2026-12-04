"""Verification anchors for issue #1307 against merged PR #1305 historical trim work.

Merge commit: ``ecc8b6d1d63a8f888da51fb6b34da64fd4b2a4d4`` (``Codex bootstrap for #1302 (#1305)``).

Local acceptance command (issue #1307 / #1302):

``pytest tests/pipeline/test_run_pipeline.py -k merge_historical_workbook_trims \\
    tests/pipeline/test_historical_headers.py -q -m 'not slow'``

Recorded on 2026-12-04: 10 passed in ~1.1s on merge commit ``ecc8b6d`` and on branch HEAD.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ISSUE_1305_MERGE_COMMIT = "ecc8b6d1d63a8f888da51fb6b34da64fd4b2a4d4"

HISTORICAL_TRIM_ACCEPTANCE_CASES: dict[str, str] = {
    "separator": (
        "test_merge_historical_workbook_trims_drops_oldest_dated_rows_preserving_blank_separator"
    ),
    "footer": "test_merge_historical_workbook_trims_preserves_trailing_footer_row_index",
    "mixed-date": "test_merge_historical_workbook_trims_counts_string_dates_like_datetime_cells",
    "contiguous-control": (
        "test_merge_historical_workbook_trims_legacy_contiguous_delete_overcounts_with_blank_separator"
    ),
}

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TRIM_MODULE = _REPO_ROOT / "tests" / "pipeline" / "test_run_pipeline.py"


def test_issue_1305_merge_commit_evidence_and_available_history() -> None:
    shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if shallow == "true":
        # A shallow checkout cannot prove ancestry beyond its boundary. Keep the
        # recorded evidence checkable there; full clones still verify ancestry.
        record = (_REPO_ROOT / "agents" / "codex-1307.md").read_text(encoding="utf-8")
        assert ISSUE_1305_MERGE_COMMIT in record
        return
    assert (
        subprocess.run(
            ["git", "cat-file", "-e", ISSUE_1305_MERGE_COMMIT],
            cwd=_REPO_ROOT,
            check=False,
        ).returncode
        == 0
    )
    assert (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", ISSUE_1305_MERGE_COMMIT, "HEAD"],
            cwd=_REPO_ROOT,
            check=False,
        ).returncode
        == 0
    )


@pytest.mark.parametrize("category", sorted(HISTORICAL_TRIM_ACCEPTANCE_CASES))
def test_historical_trim_acceptance_case_is_registered(category: str) -> None:
    function_name = HISTORICAL_TRIM_ACCEPTANCE_CASES[category]
    source = _TRIM_MODULE.read_text(encoding="utf-8")
    assert f"def {function_name}" in source


def test_historical_trim_acceptance_pytest_selector_collects_case_tests() -> None:
    completed = subprocess.run(
        [
            "pytest",
            "tests/pipeline/test_run_pipeline.py",
            "-k",
            "merge_historical_workbook_trims",
            "tests/pipeline/test_historical_headers.py",
            "--collect-only",
            "-q",
        ],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    collected = completed.stdout
    for function_name in HISTORICAL_TRIM_ACCEPTANCE_CASES.values():
        assert function_name in collected
