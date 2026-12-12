"""Runner launch helpers mirrored from RunnerLaunch.bas for unit testing.

These helpers keep launch decision logic testable in Python without Excel automation.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path

from counter_risk.runtime_paths import resolve_runtime_path

SHELL_ERROR_BASE = 7100
_OPERATOR_ACTION_PREFIX = "Operator action:"
_DATA_QUALITY_SUMMARY_FILENAME = "DATA_QUALITY_SUMMARY.txt"
_MANIFEST_FILENAME = "manifest.json"


class RunnerMode(StrEnum):
    ALL = "All"
    EX_TREND = "ExTrend"
    TREND = "Trend"


@dataclass(frozen=True)
class LaunchStatus:
    success: bool
    error_code: int
    message: str
    command: str
    exit_code: int


def _extract_operator_action(raw_message: str) -> str | None:
    marker_index = raw_message.find(_OPERATOR_ACTION_PREFIX)
    if marker_index < 0:
        return None
    action = raw_message[marker_index:].strip()
    return action or None


def map_runner_error_to_operator_message(raw_message: str) -> str:
    """Translate technical pipeline text into operator-facing guidance."""

    message = raw_message.strip()
    if not message:
        return "Operator action: review run inputs, then rerun the process."

    explicit_operator_action = _extract_operator_action(message)
    if explicit_operator_action is not None:
        return explicit_operator_action

    lowered = message.casefold()
    if "input validation" in lowered or "missing required input" in lowered:
        return (
            "Operator action: verify required input files are present and configured paths are "
            "correct, then rerun."
        )
    if (
        "reconciliation strict mode failed" in lowered
        or "cprs-ch totals mismatch" in lowered
        or "class breakdown sanity check failed" in lowered
    ):
        return (
            "Operator action: reconcile source totals/class breakdown values, apply mapping "
            "updates if needed, and rerun."
        )
    if "unmatched counterparty" in lowered or "unmapped" in lowered:
        return "Operator action: update counterparty mappings for this month and rerun."
    return "Operator action: review the run log details and rerun. Contact support if it repeats."


def format_launch_error_for_runner(status: LaunchStatus) -> str:
    """Build a concise Runner UI error string with operator guidance."""

    if status.success:
        return status.message
    guidance = map_runner_error_to_operator_message(status.message)
    return f"Error {status.error_code}: {guidance}"


def format_gui_run_failure(*, exit_code: int, message: str, command: str = "") -> str:
    """Format a GUI run failure using the shared operator-facing error mapping."""

    status = LaunchStatus(
        success=False,
        error_code=exit_code,
        message=message,
        command=command,
        exit_code=exit_code,
    )
    return format_launch_error_for_runner(status)


def parse_as_of_month(selected_date: str) -> date:
    parsed_date = date.fromisoformat(selected_date)
    if parsed_date.month == 12:
        next_month_start = date(parsed_date.year + 1, 1, 1)
    else:
        next_month_start = date(parsed_date.year, parsed_date.month + 1, 1)
    return date.fromordinal(next_month_start.toordinal() - 1)


def normalize_path_separators(raw_path: str) -> str:
    normalized_path = raw_path.strip().replace("/", "\\")
    while len(normalized_path) > 3 and normalized_path.endswith("\\"):
        normalized_path = normalized_path[:-1]
    return normalized_path


def resolve_output_root(repo_root: str, output_root: str = "runs") -> str:
    normalized_output_root = normalize_path_separators(output_root or "runs")
    if normalized_output_root.startswith("\\"):
        return normalized_output_root
    if len(normalized_output_root) >= 2 and normalized_output_root[1] == ":":
        return normalized_output_root
    return f"{normalize_path_separators(repo_root)}\\{normalized_output_root}"


def _run_folder_name(selected_date: str) -> str:
    parsed_date = parse_as_of_month(selected_date)
    return parsed_date.isoformat()


def _default_directory_exists(path: str) -> bool:
    return Path(path).is_dir()


def _run_folder_candidates(base_name: str) -> Iterator[str]:
    yield base_name
    for index in range(1, 10_000):
        yield f"{base_name}_{index}"


def resolve_output_dir(
    repo_root: str,
    selected_date: str,
    output_root: str = "runs",
    directory_exists: Callable[[str], bool] | None = None,
) -> str:
    output_root_path = resolve_output_root(repo_root, output_root)
    base_name = _run_folder_name(selected_date)
    exists = directory_exists or _default_directory_exists
    for candidate_name in _run_folder_candidates(base_name):
        candidate = f"{output_root_path}\\{candidate_name}"
        if not exists(candidate):
            return candidate
    msg = f"Unable to resolve unique output directory for {base_name}"
    raise RuntimeError(msg)


def resolve_existing_output_dir(
    repo_root: str,
    selected_date: str,
    output_root: str = "runs",
    directory_exists: Callable[[str], bool] | None = None,
) -> str:
    output_root_path = resolve_output_root(repo_root, output_root)
    base_name = _run_folder_name(selected_date)
    exists = directory_exists or _default_directory_exists
    latest_existing: str | None = None
    for candidate_name in _run_folder_candidates(base_name):
        candidate = f"{output_root_path}\\{candidate_name}"
        if exists(candidate):
            latest_existing = candidate
            continue
        break
    return latest_existing or f"{output_root_path}\\{base_name}"


def resolve_data_quality_summary_path(
    repo_root: str, selected_date: str, output_root: str = "runs"
) -> str:
    return f"{resolve_output_dir(repo_root, selected_date, output_root)}\\{_DATA_QUALITY_SUMMARY_FILENAME}"


def resolve_manifest_path(repo_root: str, selected_date: str, output_root: str = "runs") -> str:
    return f"{resolve_output_dir(repo_root, selected_date, output_root)}\\{_MANIFEST_FILENAME}"


def resolve_ppt_output_dir(repo_root: str, selected_date: str, output_root: str = "runs") -> str:
    return resolve_output_dir(repo_root, selected_date, output_root)


def resolve_config_path(run_mode: RunnerMode) -> str:
    if run_mode is RunnerMode.ALL:
        return "config\\all_programs.yml"
    if run_mode is RunnerMode.EX_TREND:
        return "config\\ex_trend.yml"
    return "config\\trend.yml"


def _workflow_config_relative_path(run_mode: RunnerMode) -> Path:
    if run_mode is RunnerMode.ALL:
        return Path("config") / "all_programs.yml"
    if run_mode is RunnerMode.EX_TREND:
        return Path("config") / "ex_trend.yml"
    return Path("config") / "trend.yml"


def resolve_workflow_config_file_for_runner_arguments(run_mode: RunnerMode) -> str:
    """Return an absolute config path string for CLI arguments (mirrors Runner VBA).

    Source mode anchors relative bundle paths at the repository root (not ``Path.cwd()``)
    so dry-run and workflow runs resolve the same YAML whether or not the process was
    started from an unrelated working directory. Frozen mode resolves through
    ``resolve_runtime_path`` (``COUNTER_RISK_BUNDLE_ROOT`` / ``_MEIPASS`` / executable dir).
    """

    relative = _workflow_config_relative_path(run_mode)
    if getattr(sys, "frozen", False):
        resolved = resolve_runtime_path(relative)
    else:
        repo_root = Path(__file__).resolve().parents[2]
        resolved = (repo_root / relative).resolve()
    return normalize_path_separators(str(resolved))


def resolve_settings_path(temp_root: str | None = None) -> str:
    root = temp_root or os.environ.get("TEMP") or tempfile.gettempdir()
    normalized_root = normalize_path_separators(root)
    return f"{normalized_root}\\counter-risk-runner-settings.json"


def build_runner_settings_payload(
    *,
    input_root: str,
    discovery_mode: str,
    strict_policy: str,
    formatting_profile: str,
    output_root: str,
) -> str:
    payload = {
        "input_root": input_root.strip(),
        "discovery_mode": discovery_mode.strip(),
        "strict_policy": strict_policy.strip(),
        "formatting_profile": formatting_profile.strip(),
        "output_root": output_root.strip(),
    }
    return json.dumps(payload, sort_keys=True)


def write_runner_settings_file(settings_payload: str, settings_path: str) -> None:
    target = Path(settings_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(settings_payload, encoding="utf-8")


def build_command(
    run_mode: RunnerMode, selected_date: str, output_dir: str, settings_path: str | None = None
) -> str:
    # Keep date validation behavior aligned with VBA parser semantics.
    parsed_date = parse_as_of_month(selected_date)
    config_path = resolve_workflow_config_file_for_runner_arguments(run_mode)
    selected_settings_path = settings_path or resolve_settings_path()
    return (
        "run "
        f'--config "{config_path}" '
        f'--as-of-date "{parsed_date.isoformat()}" '
        f'--output-dir "{output_dir}" '
        f'--settings "{selected_settings_path}"'
    )


def build_discovery_dry_run_command(
    run_mode: RunnerMode, selected_date: str, settings_path: str | None = None
) -> str:
    parsed_date = parse_as_of_month(selected_date)
    config_path = resolve_workflow_config_file_for_runner_arguments(run_mode)
    selected_settings_path = settings_path or resolve_settings_path()
    return (
        "run --dry-run-discovery "
        f'--config "{config_path}" '
        f'--as-of-month "{parsed_date.isoformat()}" '
        f'--settings "{selected_settings_path}"'
    )


def build_discovery_run_command(
    run_mode: RunnerMode, selected_date: str, output_dir: str, settings_path: str | None = None
) -> str:
    parsed_date = parse_as_of_month(selected_date)
    config_path = resolve_workflow_config_file_for_runner_arguments(run_mode)
    selected_settings_path = settings_path or resolve_settings_path()
    return (
        "run --discover "
        f'--config "{config_path}" '
        f'--as-of-month "{parsed_date.isoformat()}" '
        f'--output-dir "{output_dir}" '
        f'--settings "{selected_settings_path}"'
    )


def open_output_folder(
    *,
    repo_root: str,
    selected_date: str,
    directory_exists: Callable[[str], bool],
    open_directory: Callable[[str], int],
) -> LaunchStatus:
    output_dir = resolve_existing_output_dir(
        repo_root, selected_date, directory_exists=directory_exists
    )
    if not directory_exists(output_dir):
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE,
            message=f"Directory not found: {output_dir}",
            command=output_dir,
            exit_code=-1,
        )

    try:
        exit_code = int(open_directory(output_dir))
    except Exception as exc:  # pragma: no cover - defensive parity with VBA error flow
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + 1,
            message=str(exc),
            command=output_dir,
            exit_code=-1,
        )

    if exit_code != 0:
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + exit_code,
            message=f"Process exited with code {exit_code}",
            command=output_dir,
            exit_code=exit_code,
        )

    return LaunchStatus(
        success=True,
        error_code=0,
        message="Success",
        command=output_dir,
        exit_code=0,
    )


def open_data_quality_summary(
    *,
    repo_root: str,
    selected_date: str,
    file_exists: Callable[[str], bool],
    open_file: Callable[[str], int],
) -> LaunchStatus:
    summary_path = (
        f"{resolve_existing_output_dir(repo_root, selected_date)}\\{_DATA_QUALITY_SUMMARY_FILENAME}"
    )
    if not file_exists(summary_path):
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + 2,
            message=f"Summary not found: {summary_path}",
            command=summary_path,
            exit_code=-1,
        )

    try:
        exit_code = int(open_file(summary_path))
    except Exception as exc:  # pragma: no cover - defensive parity with VBA error flow
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + 3,
            message=str(exc),
            command=summary_path,
            exit_code=-1,
        )

    if exit_code != 0:
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + exit_code,
            message=f"Process exited with code {exit_code}",
            command=summary_path,
            exit_code=exit_code,
        )

    return LaunchStatus(
        success=True,
        error_code=0,
        message="Success",
        command=summary_path,
        exit_code=0,
    )


def open_manifest(
    *,
    repo_root: str,
    selected_date: str,
    file_exists: Callable[[str], bool],
    open_file: Callable[[str], int],
) -> LaunchStatus:
    manifest_path = f"{resolve_existing_output_dir(repo_root, selected_date)}\\{_MANIFEST_FILENAME}"
    if not file_exists(manifest_path):
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + 4,
            message=f"Manifest not found: {manifest_path}",
            command=manifest_path,
            exit_code=-1,
        )
    try:
        exit_code = int(open_file(manifest_path))
    except Exception as exc:  # pragma: no cover - defensive parity with VBA error flow
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + 5,
            message=str(exc),
            command=manifest_path,
            exit_code=-1,
        )
    if exit_code != 0:
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + exit_code,
            message=f"Process exited with code {exit_code}",
            command=manifest_path,
            exit_code=exit_code,
        )
    return LaunchStatus(
        success=True,
        error_code=0,
        message="Success",
        command=manifest_path,
        exit_code=0,
    )


def open_ppt_output_folder(
    *,
    repo_root: str,
    selected_date: str,
    directory_exists: Callable[[str], bool],
    open_directory: Callable[[str], int],
) -> LaunchStatus:
    ppt_dir = resolve_existing_output_dir(
        repo_root, selected_date, directory_exists=directory_exists
    )
    if not directory_exists(ppt_dir):
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + 6,
            message=f"PPT output folder not found: {ppt_dir}",
            command=ppt_dir,
            exit_code=-1,
        )
    try:
        exit_code = int(open_directory(ppt_dir))
    except Exception as exc:  # pragma: no cover - defensive parity with VBA error flow
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + 7,
            message=str(exc),
            command=ppt_dir,
            exit_code=-1,
        )
    if exit_code != 0:
        return LaunchStatus(
            success=False,
            error_code=SHELL_ERROR_BASE + exit_code,
            message=f"Process exited with code {exit_code}",
            command=ppt_dir,
            exit_code=exit_code,
        )
    return LaunchStatus(
        success=True,
        error_code=0,
        message="Success",
        command=ppt_dir,
        exit_code=0,
    )


_STATUS_COLOR_LABELS: dict[str, str] = {
    "GREEN": "GREEN - Safe to send",
    "YELLOW": "YELLOW - Review warnings",
    "RED": "RED - Do not send",
}


def read_overall_status_color(summary_path: str | Path) -> str:
    """Read a DATA_QUALITY_SUMMARY.txt and extract the overall status color."""
    path = Path(summary_path)
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        upper_line = line.upper()
        if "(GREEN)" in upper_line:
            return "GREEN"
        if "(RED)" in upper_line:
            return "RED"
        if "(YELLOW)" in upper_line:
            return "YELLOW"
    return ""


_MANIFEST_STATUS_COLORS = {"info": "GREEN", "warn": "YELLOW", "fail": "RED"}


def read_manifest_data_quality_color(run_dir: Path) -> str:
    """Map manifest.data_quality.overall_status to a Runner color label."""
    manifest_path = run_dir / _MANIFEST_FILENAME
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    data_quality = payload.get("data_quality")
    if not isinstance(data_quality, dict):
        return ""
    status = data_quality.get("overall_status")
    if not isinstance(status, str):
        return ""
    return _MANIFEST_STATUS_COLORS.get(status.strip().lower(), "")


def resolve_run_folder_data_quality_color(run_dir: Path) -> str:
    """Resolve the operator-facing verdict for a run folder.

    ``DATA_QUALITY_SUMMARY.txt`` is authoritative when present; manifest
    ``data_quality.overall_status`` is used only as a readback fallback.
    """
    color = read_overall_status_color(run_dir / _DATA_QUALITY_SUMMARY_FILENAME)
    if color:
        return color
    return read_manifest_data_quality_color(run_dir)


def data_quality_status_label(status_color: str) -> str:
    """Map a status color string to a Runner UI display label."""
    return _STATUS_COLOR_LABELS.get(status_color.upper(), "")
