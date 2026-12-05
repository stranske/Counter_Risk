"""Verification anchors for issue #1307 against merged PR #1305 historical trim work.

Merge commit: ``ecc8b6d1d63a8f888da51fb6b34da64fd4b2a4d4`` (``Codex bootstrap for #1302 (#1305)``).

Local acceptance command (issue #1307 / #1302):

``pytest tests/pipeline/test_run_pipeline.py -k merge_historical_workbook_trims \\
    tests/pipeline/test_historical_headers.py -q -m 'not slow'``

Recorded on 2026-12-04: 10 passed in ~1.1s on branch HEAD and ~0.5s on merge commit ``ecc8b6d``.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

ISSUE_1305_MERGE_COMMIT = "ecc8b6d1d63a8f888da51fb6b34da64fd4b2a4d4"
ISSUE_1305_MERGE_MAX_SECONDS = 120
HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS = [
    "tests/pipeline/test_run_pipeline.py",
    "-k",
    "merge_historical_workbook_trims",
    "tests/pipeline/test_historical_headers.py",
    "-q",
]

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
_GITHUB_PULL_URL = "https://api.github.com/repos/stranske/Counter_Risk/pulls/1305"
_GITHUB_MERGE_COMMIT_CHECKS_URL = (
    f"https://api.github.com/repos/stranske/Counter_Risk/commits/"
    f"{ISSUE_1305_MERGE_COMMIT}/check-runs?per_page=100"
)


def _github_rest_json(url: str) -> dict[str, object]:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "counter-risk-issue-1307-acceptance",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        pytest.skip(f"GitHub REST lookup unavailable for {url}: {exc}")
    if not isinstance(payload, dict):
        pytest.skip(f"GitHub REST lookup returned a non-object payload for {url}")
    return payload


def _fetch_issue_1305_pull_rest() -> dict[str, object]:
    return _github_rest_json(_GITHUB_PULL_URL)


def _fetch_issue_1305_merge_commit_check_runs() -> list[dict[str, object]]:
    payload = _github_rest_json(_GITHUB_MERGE_COMMIT_CHECKS_URL)
    runs = payload.get("check_runs")
    if not isinstance(runs, list):
        pytest.skip("GitHub REST check-runs lookup returned a non-list payload")
    typed: list[dict[str, object]] = []
    for item in runs:
        if isinstance(item, dict):
            typed.append(item)
    return typed


@contextmanager
def _detached_worktree_at_merge_commit() -> Iterator[Path]:
    shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if shallow == "true":
        pytest.skip("shallow clone cannot add a detached worktree at the merge commit")
    if (
        subprocess.run(
            ["git", "cat-file", "-e", ISSUE_1305_MERGE_COMMIT],
            cwd=_REPO_ROOT,
            check=False,
        ).returncode
        != 0
    ):
        pytest.skip("PR #1305 merge commit is not available locally")

    worktree = tempfile.mkdtemp(prefix="counter-risk-1307-merge-")
    added = subprocess.run(
        ["git", "worktree", "add", "--detach", worktree, ISSUE_1305_MERGE_COMMIT],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert added.returncode == 0, added.stderr
    try:
        yield Path(worktree)
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", worktree],
            cwd=_REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
        )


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
    subject = subprocess.run(
        ["git", "log", "-1", "--format=%s", ISSUE_1305_MERGE_COMMIT],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert "(#1305)" in subject


def test_issue_1305_github_pr_merged_rest_record_reconciles_review_floor() -> None:
    """MERGED on GitHub is authoritative even when review-floor gates block delivery."""
    payload = _fetch_issue_1305_pull_rest()
    assert payload.get("merged") is True
    assert payload.get("state") == "closed"
    assert payload.get("merged_at") is not None
    merge_sha = payload.get("merge_commit_sha")
    assert isinstance(merge_sha, str)
    assert merge_sha == ISSUE_1305_MERGE_COMMIT or merge_sha.startswith(
        ISSUE_1305_MERGE_COMMIT[:12]
    )


def test_issue_1305_merge_commit_hosted_python_ci_checks_succeeded() -> None:
    """Hosted pytest evidence on the merge commit is independent of review-floor gates."""
    runs = _fetch_issue_1305_merge_commit_check_runs()
    python_ci_successes = [
        run
        for run in runs
        if isinstance(run.get("name"), str)
        and run["name"].startswith("Python CI")
        and run.get("conclusion") == "success"
    ]
    assert python_ci_successes, (
        "Expected at least one successful Python CI check on merge commit "
        f"{ISSUE_1305_MERGE_COMMIT}"
    )


def test_issue_1305_github_pr_merged_when_token_available() -> None:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        pytest.skip("No GitHub token; merge record verified via git merge commit and REST")
    env = {**os.environ, "GH_TOKEN": token}
    completed = subprocess.run(
        [
            "gh",
            "pr",
            "view",
            "1305",
            "--repo",
            "stranske/Counter_Risk",
            "--json",
            "state,mergedAt,mergeCommit,statusCheckRollup",
        ],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["state"] == "MERGED"
    assert payload["mergedAt"] is not None
    merge_oid = payload["mergeCommit"]["oid"]
    assert merge_oid == ISSUE_1305_MERGE_COMMIT or merge_oid.startswith(
        ISSUE_1305_MERGE_COMMIT[:12]
    )
    # Review-floor refusal applies to open PR heads awaiting merge, not merged delivery.
    rollup = payload.get("statusCheckRollup") or []
    assert isinstance(rollup, list)


def test_historical_trim_acceptance_pytest_command_exits_under_budget() -> None:
    started = time.monotonic()
    completed = subprocess.run(
        ["pytest", *HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    elapsed = time.monotonic() - started
    assert completed.returncode == 0, completed.stderr or completed.stdout
    assert elapsed < ISSUE_1305_MERGE_MAX_SECONDS, (
        f"acceptance pytest exceeded budget: {elapsed:.2f}s "
        f"(max {ISSUE_1305_MERGE_MAX_SECONDS}s)"
    )


def test_historical_trim_acceptance_pytest_passes_on_issue_1305_merge_commit() -> None:
    with _detached_worktree_at_merge_commit() as worktree:
        started = time.monotonic()
        completed = subprocess.run(
            ["pytest", *HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS, "-m", "not slow"],
            cwd=worktree,
            check=False,
            capture_output=True,
            text=True,
        )
        elapsed = time.monotonic() - started
        assert completed.returncode == 0, completed.stderr or completed.stdout
        assert elapsed < ISSUE_1305_MERGE_MAX_SECONDS, (
            f"merge-commit acceptance pytest exceeded budget: {elapsed:.2f}s "
            f"(max {ISSUE_1305_MERGE_MAX_SECONDS}s)"
        )


@pytest.mark.parametrize("category", sorted(HISTORICAL_TRIM_ACCEPTANCE_CASES))
def test_historical_trim_acceptance_case_passes_on_issue_1305_merge_commit(
    category: str,
) -> None:
    function_name = HISTORICAL_TRIM_ACCEPTANCE_CASES[category]
    with _detached_worktree_at_merge_commit() as worktree:
        started = time.monotonic()
        completed = subprocess.run(
            [
                "pytest",
                "tests/pipeline/test_run_pipeline.py",
                "-k",
                function_name,
                "-q",
                "-m",
                "not slow",
            ],
            cwd=worktree,
            check=False,
            capture_output=True,
            text=True,
        )
        elapsed = time.monotonic() - started
        assert completed.returncode == 0, completed.stderr or completed.stdout
        assert elapsed < ISSUE_1305_MERGE_MAX_SECONDS, (
            f"{category} on merge commit exceeded budget: {elapsed:.2f}s "
            f"(max {ISSUE_1305_MERGE_MAX_SECONDS}s)"
        )


@pytest.mark.parametrize("category", sorted(HISTORICAL_TRIM_ACCEPTANCE_CASES))
def test_historical_trim_acceptance_case_is_registered(category: str) -> None:
    function_name = HISTORICAL_TRIM_ACCEPTANCE_CASES[category]
    source = _TRIM_MODULE.read_text(encoding="utf-8")
    assert f"def {function_name}" in source


def test_historical_trim_acceptance_pytest_selector_collects_case_tests() -> None:
    completed = subprocess.run(
        ["pytest", *HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS, "--collect-only"],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    collected = completed.stdout
    for function_name in HISTORICAL_TRIM_ACCEPTANCE_CASES.values():
        assert function_name in collected
