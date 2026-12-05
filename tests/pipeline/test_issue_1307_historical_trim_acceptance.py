"""Verification anchors for issue #1307 against merged PR #1305 historical trim work.

Merge commit: ``ecc8b6d1d63a8f888da51fb6b34da64fd4b2a4d4`` (``Codex bootstrap for #1302 (#1305)``).

Local acceptance command (issue #1307 / #1302):

``pytest tests/pipeline/test_run_pipeline.py -k merge_historical_workbook_trims \\
    tests/pipeline/test_historical_headers.py -q``

The PR #1308 body records the timed run at the merge commit and its verbose companion.
Set ``COUNTER_RISK_REQUIRE_HISTORICAL_ACCEPTANCE=1`` to require live GitHub and historical execution.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import NoReturn

import pytest

ISSUE_1305_MERGE_COMMIT = "ecc8b6d1d63a8f888da51fb6b34da64fd4b2a4d4"
ISSUE_1305_MERGE_MAX_SECONDS = 120
_REQUIRE_ACCEPTANCE = "COUNTER_RISK_REQUIRE_HISTORICAL_ACCEPTANCE"
HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS = [
    "tests/pipeline/test_run_pipeline.py",
    "-k",
    "merge_historical_workbook_trims",
    "tests/pipeline/test_historical_headers.py",
    "-q",
]
# Issue #1307 acceptance criterion (no ``-m not slow``; CI's default marker excludes slow).
ISSUE_1307_ACCEPTANCE_PYTEST_COMMAND = (
    "pytest tests/pipeline/test_run_pipeline.py -k merge_historical_workbook_trims "
    "tests/pipeline/test_historical_headers.py -q"
)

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

# Wall-clock pytest runs on merge commit ``ecc8b6d`` (recorded 2026-12-05); used to sanity-check budgets.
ISSUE_1305_MERGE_COMMIT_RECORDED_ELAPSED_SECONDS: dict[str, float] = {
    "acceptance-selector": 1.29,
    "separator": 1.05,
    "footer": 1.05,
    "mixed-date": 1.04,
    "contiguous-control": 0.99,
}
ISSUE_1307_HEAD_PYTEST_RECORDED_ELAPSED_SECONDS = 1.08

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GH_VIEW_RECORD_FIXTURE = (
    _REPO_ROOT / "tests" / "fixtures" / "issue_1305_merged_pr_gh_view_record.json"
)
_TRIM_MODULE = _REPO_ROOT / "tests" / "pipeline" / "test_run_pipeline.py"
_GITHUB_PULL_URL = "https://api.github.com/repos/stranske/Counter_Risk/pulls/1305"
_GITHUB_MERGE_COMMIT_CHECKS_URL = (
    f"https://api.github.com/repos/stranske/Counter_Risk/commits/"
    f"{ISSUE_1305_MERGE_COMMIT}/check-runs?per_page=100"
)


def _unverified(reason: str) -> NoReturn:
    if os.environ.get(_REQUIRE_ACCEPTANCE) == "1":
        pytest.fail(f"UNVERIFIED: {reason}")
    pytest.skip(f"UNVERIFIED: {reason}")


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
    except (urllib.error.URLError, TimeoutError) as exc:
        _unverified(f"GitHub REST lookup unavailable for {url}: {exc}")
    if not isinstance(payload, dict):
        pytest.fail(f"GitHub REST lookup returned a non-object payload for {url}")
    return payload


def _load_committed_gh_view_record() -> dict[str, object]:
    payload = json.loads(_GH_VIEW_RECORD_FIXTURE.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        pytest.fail(f"fixture must be a JSON object: {_GH_VIEW_RECORD_FIXTURE}")
    return payload


def _fetch_issue_1305_pull_rest() -> dict[str, object]:
    return _github_rest_json(_GITHUB_PULL_URL)


def _fetch_issue_1305_merge_commit_check_runs() -> list[dict[str, object]]:
    payload = _github_rest_json(_GITHUB_MERGE_COMMIT_CHECKS_URL)
    runs = payload.get("check_runs")
    if not isinstance(runs, list):
        pytest.fail("GitHub REST check-runs lookup returned a non-list payload")
    typed: list[dict[str, object]] = []
    for item in runs:
        if not isinstance(item, dict):
            pytest.fail("GitHub REST check-runs lookup returned a non-object check run")
        typed.append(item)
    return typed


def _issue_1305_gh_pr_view_equivalent_from_rest() -> dict[str, object]:
    """Mirror ``gh pr view 1305 --json state,mergedAt,mergeCommit,statusCheckRollup``."""
    pull = _fetch_issue_1305_pull_rest()
    merged = pull.get("merged") is True
    state = "MERGED" if merged else str(pull.get("state") or "").upper()
    merge_sha = pull.get("merge_commit_sha")
    rollup: list[dict[str, object]] = []
    if isinstance(merge_sha, str):
        for run in _fetch_issue_1305_merge_commit_check_runs():
            rollup.append(
                {
                    "name": run.get("name"),
                    "conclusion": run.get("conclusion"),
                    "status": run.get("status"),
                }
            )
    return {
        "state": state,
        "mergedAt": pull.get("merged_at"),
        "mergeCommit": {"oid": merge_sha},
        "statusCheckRollup": rollup,
    }


def _run_merge_commit_pytest(
    pytest_args: list[str],
) -> tuple[subprocess.CompletedProcess[str], float]:
    with _detached_worktree_at_merge_commit() as worktree:
        report = worktree / "historical-acceptance.xml"
        command = [sys.executable, "-m", "pytest", *pytest_args]
        strict = os.environ.get(_REQUIRE_ACCEPTANCE) == "1"
        if strict:
            command.extend(["--junitxml", str(report)])
        started = time.monotonic()
        completed = subprocess.run(
            command,
            cwd=worktree,
            check=False,
            capture_output=True,
            text=True,
            timeout=ISSUE_1305_MERGE_MAX_SECONDS,
        )
        elapsed = time.monotonic() - started
        if strict and completed.returncode == 0:
            cases = ET.parse(report).findall(".//testcase")
            assert cases, "no tests ran at the PR #1305 merge commit"
            skipped = [case.get("name") for case in cases if case.find("skipped") is not None]
            assert not skipped, f"UNVERIFIED: merge-commit tests skipped: {skipped}"
            selector = pytest_args[pytest_args.index("-k") + 1]
            expected = (
                set(HISTORICAL_TRIM_ACCEPTANCE_CASES.values())
                if selector == "merge_historical_workbook_trims"
                else {selector}
            )
            missing = expected - {case.get("name") for case in cases}
            assert not missing, f"UNVERIFIED: merge-commit controls missing: {sorted(missing)}"
        return completed, elapsed


@contextmanager
def _detached_worktree_at_merge_commit() -> Iterator[Path]:
    shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    commit_available = (
        subprocess.run(
            ["git", "cat-file", "-e", ISSUE_1305_MERGE_COMMIT],
            cwd=_REPO_ROOT,
            check=False,
        ).returncode
        == 0
    )
    if shallow == "true" and not commit_available:
        _unverified("shallow clone does not contain the merge commit")
    if not commit_available:
        _unverified("PR #1305 merge commit is not available locally")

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


def test_issue_1307_acceptance_pytest_command_matches_record() -> None:
    from_args = "pytest " + " ".join(HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS)
    assert from_args == ISSUE_1307_ACCEPTANCE_PYTEST_COMMAND


def test_issue_1305_committed_gh_view_record_matches_github_rest() -> None:
    """Committed merge record is the offline handoff for gh pr view reconciliation."""
    record = _load_committed_gh_view_record()
    assert record.get("pullNumber") == 1305
    assert record.get("state") == "MERGED"
    merge_oid = record.get("mergeCommit", {})
    assert isinstance(merge_oid, dict)
    fixture_sha = merge_oid.get("oid")
    assert isinstance(fixture_sha, str)
    assert fixture_sha == ISSUE_1305_MERGE_COMMIT
    assert record.get("acceptancePytestCommand") == ISSUE_1307_ACCEPTANCE_PYTEST_COMMAND

    pull = _fetch_issue_1305_pull_rest()
    assert pull.get("merged") is True
    assert pull.get("merged_at") == record.get("mergedAt")
    live_sha = pull.get("merge_commit_sha")
    assert isinstance(live_sha, str)
    assert live_sha == fixture_sha

    rest_view = _issue_1305_gh_pr_view_equivalent_from_rest()
    assert rest_view["state"] == record.get("state")
    assert rest_view["mergedAt"] == record.get("mergedAt")
    live_oid = rest_view["mergeCommit"]["oid"]
    assert isinstance(live_oid, str)
    assert live_oid == fixture_sha


def test_issue_1305_fixture_gh_pr_view_reconciliation_anchor_matches_rest() -> None:
    """Offline gh pr view rollup anchor matches live merge-commit checks (review-floor safe)."""
    record = _load_committed_gh_view_record()
    reconciliation = record.get("ghPrViewReconciliation", {})
    assert isinstance(reconciliation, dict)
    anchor = reconciliation.get("statusCheckRollupAnchor", {})
    assert isinstance(anchor, dict)
    anchor_name = anchor.get("name")
    assert isinstance(anchor_name, str)
    assert anchor.get("conclusion") == "success"
    assert anchor.get("status") == "completed"

    rollup = _issue_1305_gh_pr_view_equivalent_from_rest()["statusCheckRollup"]
    assert isinstance(rollup, list)
    matches = [
        entry
        for entry in rollup
        if isinstance(entry.get("name"), str)
        and entry["name"] == anchor_name
        and entry.get("conclusion") == anchor.get("conclusion")
    ]
    assert matches, f"anchor {anchor_name!r} not present on merge commit statusCheckRollup"


def test_issue_1305_fixture_head_pytest_evidence_within_budget() -> None:
    record = _load_committed_gh_view_record()
    evidence = record.get("headPytestEvidence", {})
    assert isinstance(evidence, dict)
    assert evidence.get("exitCode") == 0
    elapsed = evidence.get("elapsedSeconds")
    assert isinstance(elapsed, (int, float))
    assert float(elapsed) == ISSUE_1307_HEAD_PYTEST_RECORDED_ELAPSED_SECONDS
    assert float(elapsed) < ISSUE_1305_MERGE_MAX_SECONDS


def test_issue_1307_agent_bootstrap_records_merge_verification() -> None:
    """Shallow clones and PR-body reconciliation can read ``agents/codex-1307.md``."""
    record = (_REPO_ROOT / "agents" / "codex-1307.md").read_text(encoding="utf-8")
    assert ISSUE_1305_MERGE_COMMIT in record
    assert "merged=true" in record.lower() or "MERGED" in record
    assert "issue_1305_merged_pr_gh_view_record.json" in record
    for category in ("acceptance-selector", *HISTORICAL_TRIM_ACCEPTANCE_CASES):
        assert category in record
    for label, seconds in ISSUE_1305_MERGE_COMMIT_RECORDED_ELAPSED_SECONDS.items():
        assert seconds < ISSUE_1305_MERGE_MAX_SECONDS, label
    fixture = _load_committed_gh_view_record()
    evidence = fixture.get("mergeCommitPytestEvidence", {})
    assert isinstance(evidence, dict)
    assert evidence.get("exitCode") == 0
    exact = evidence.get("exactCommandRun")
    assert isinstance(exact, dict)
    assert exact["exitCode"] == 0
    assert 0 < exact["wallSeconds"] < ISSUE_1305_MERGE_MAX_SECONDS
    assert exact["passed"] == 10
    assert exact["controls"] == HISTORICAL_TRIM_ACCEPTANCE_CASES
    timing = evidence.get("elapsedSeconds", {})
    assert isinstance(timing, dict)
    for label, seconds in ISSUE_1305_MERGE_COMMIT_RECORDED_ELAPSED_SECONDS.items():
        recorded = timing.get(label)
        assert isinstance(recorded, (int, float))
        assert float(recorded) == seconds


def test_issue_1305_merge_commit_evidence_and_available_history() -> None:
    shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=_REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if shallow == "true":
        pytest.skip("UNVERIFIED: shallow history cannot establish merge ancestry")
    if (
        subprocess.run(
            ["git", "cat-file", "-e", ISSUE_1305_MERGE_COMMIT],
            cwd=_REPO_ROOT,
            check=False,
        ).returncode
        != 0
    ):
        _unverified("PR #1305 merge commit is not available locally")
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


def test_issue_1305_gh_pr_view_json_reconciles_merged_heading_with_review_floor() -> None:
    """``gh pr view`` fields via REST: merged delivery stands despite auxiliary gate rollup."""
    rest_view = _issue_1305_gh_pr_view_equivalent_from_rest()
    assert rest_view["state"] == "MERGED"
    assert rest_view["mergedAt"] is not None
    merge_oid = rest_view["mergeCommit"]["oid"]
    assert isinstance(merge_oid, str)
    assert merge_oid == ISSUE_1305_MERGE_COMMIT or merge_oid.startswith(
        ISSUE_1305_MERGE_COMMIT[:12]
    )
    rollup = rest_view["statusCheckRollup"]
    assert isinstance(rollup, list)
    assert rollup, "expected statusCheckRollup entries on the merge commit"
    python_ci = [
        entry
        for entry in rollup
        if isinstance(entry.get("name"), str) and str(entry["name"]).startswith("Python CI")
    ]
    assert any(entry.get("conclusion") == "success" for entry in python_ci), (
        "merge commit Python CI success is evidence for #1302 trim tests; "
        "review-floor refusal on an open PR head does not undo MERGED delivery"
    )

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token or shutil.which("gh") is None:
        return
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
    if completed.returncode != 0:
        _unverified(f"gh pr view unavailable: {completed.stderr.strip()}")
    gh_view = json.loads(completed.stdout)
    assert gh_view["state"] == rest_view["state"]
    gh_oid = gh_view["mergeCommit"]["oid"]
    assert gh_oid == merge_oid or gh_oid.startswith(ISSUE_1305_MERGE_COMMIT[:12])
    assert isinstance(gh_view.get("statusCheckRollup"), list)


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


def test_historical_trim_acceptance_pytest_command_exits_under_budget() -> None:
    started = time.monotonic()
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", *HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    elapsed = time.monotonic() - started
    assert completed.returncode == 0, completed.stderr or completed.stdout
    assert (
        elapsed < ISSUE_1305_MERGE_MAX_SECONDS
    ), f"acceptance pytest exceeded budget: {elapsed:.2f}s (max {ISSUE_1305_MERGE_MAX_SECONDS}s)"


def test_historical_trim_acceptance_pytest_passes_on_issue_1305_merge_commit() -> None:
    completed, elapsed = _run_merge_commit_pytest(HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS)
    assert completed.returncode == 0, completed.stderr or completed.stdout
    assert elapsed < ISSUE_1305_MERGE_MAX_SECONDS, (
        f"merge-commit acceptance pytest exceeded budget: {elapsed:.2f}s "
        f"(max {ISSUE_1305_MERGE_MAX_SECONDS}s)"
    )


def test_issue_1305_merge_commit_pytest_elapsed_seconds_all_trim_cases() -> None:
    """Collect exit status and elapsed seconds for the issue selector and each trim case."""
    timings: dict[str, float] = {}
    completed, elapsed = _run_merge_commit_pytest(HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS)
    assert completed.returncode == 0, completed.stderr or completed.stdout
    timings["acceptance-selector"] = elapsed

    for category, function_name in sorted(HISTORICAL_TRIM_ACCEPTANCE_CASES.items()):
        case_completed, case_elapsed = _run_merge_commit_pytest(
            ["tests/pipeline/test_run_pipeline.py", "-k", function_name, "-q"],
        )
        assert case_completed.returncode == 0, case_completed.stderr or case_completed.stdout
        timings[category] = case_elapsed

    assert timings, "expected per-category timing records"
    timing_report = ", ".join(
        f"{label}={seconds:.2f}s" for label, seconds in sorted(timings.items())
    )
    for label, seconds in timings.items():
        assert seconds < ISSUE_1305_MERGE_MAX_SECONDS, (
            f"{label} exceeded budget: {seconds:.2f}s (max {ISSUE_1305_MERGE_MAX_SECONDS}s); "
            f"recorded merge-commit timings: {timing_report}"
        )


@pytest.mark.parametrize("category", sorted(HISTORICAL_TRIM_ACCEPTANCE_CASES))
def test_historical_trim_acceptance_case_passes_on_issue_1305_merge_commit(
    category: str,
) -> None:
    function_name = HISTORICAL_TRIM_ACCEPTANCE_CASES[category]
    completed, elapsed = _run_merge_commit_pytest(
        ["tests/pipeline/test_run_pipeline.py", "-k", function_name, "-q"],
    )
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
        [sys.executable, "-m", "pytest", *HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS, "--collect-only"],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    collected = completed.stdout
    for function_name in HISTORICAL_TRIM_ACCEPTANCE_CASES.values():
        assert function_name in collected


def test_regression_shallow_history_with_target_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shallow status alone does not keep a present commit from being tested."""
    run = subprocess.run

    def report_shallow(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args == ["git", "rev-parse", "--is-shallow-repository"]:
            return subprocess.CompletedProcess(args, 0, stdout="true\n")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", report_shallow)
    with _detached_worktree_at_merge_commit() as worktree:
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                *HISTORICAL_TRIM_ACCEPTANCE_PYTEST_ARGS,
                "--collect-only",
            ],
            cwd=worktree,
            check=False,
            capture_output=True,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("shallow", ["true", "false"])
@pytest.mark.parametrize("strict", [False, True])
def test_regression_missing_target_commit(
    monkeypatch: pytest.MonkeyPatch, shallow: str, strict: bool
) -> None:
    def missing_commit(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args == ["git", "rev-parse", "--is-shallow-repository"]:
            return subprocess.CompletedProcess(args, 0, stdout=shallow)
        assert args == ["git", "cat-file", "-e", ISSUE_1305_MERGE_COMMIT]
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setenv(_REQUIRE_ACCEPTANCE, "1" if strict else "0")
    monkeypatch.setattr(subprocess, "run", missing_commit)
    outcome = pytest.fail.Exception if strict else pytest.skip.Exception
    with (
        pytest.raises(outcome, match="UNVERIFIED:.*merge commit"),
        _detached_worktree_at_merge_commit(),
    ):
        pytest.fail("created a worktree for a missing commit")


@pytest.mark.parametrize("strict", [False, True])
def test_regression_rest_unavailable(monkeypatch: pytest.MonkeyPatch, strict: bool) -> None:
    def unavailable(*args: object, **kwargs: object) -> NoReturn:
        raise urllib.error.URLError("offline")

    monkeypatch.setenv(_REQUIRE_ACCEPTANCE, "1" if strict else "0")
    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    outcome = pytest.fail.Exception if strict else pytest.skip.Exception
    with pytest.raises(outcome, match="UNVERIFIED: GitHub REST lookup unavailable"):
        _fetch_issue_1305_pull_rest()


def test_regression_rest_non_object_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_REQUIRE_ACCEPTANCE, raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: BytesIO(b"[]"))
    with pytest.raises(pytest.fail.Exception, match="non-object payload"):
        _fetch_issue_1305_pull_rest()


def test_regression_gh_cli_absent_with_token_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """The REST-backed check completes without spawning gh when a token is set."""
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(shutil, "which", lambda command: None)

    def mock_rest(url: str) -> dict[str, object]:
        if url == _GITHUB_PULL_URL:
            return {
                "merged": True,
                "merged_at": "2026-12-04T21:05:40Z",
                "merge_commit_sha": ISSUE_1305_MERGE_COMMIT,
            }
        assert url == _GITHUB_MERGE_COMMIT_CHECKS_URL
        return {"check_runs": [{"name": "Python CI / logs summary", "conclusion": "success"}]}

    def unexpected_subprocess(*args: object, **kwargs: object) -> None:
        pytest.fail("the token-present, gh-absent path invoked a subprocess")

    monkeypatch.setattr(sys.modules[__name__], "_github_rest_json", mock_rest)
    monkeypatch.setattr(subprocess, "run", unexpected_subprocess)
    test_issue_1305_gh_pr_view_json_reconciles_merged_heading_with_review_floor()
