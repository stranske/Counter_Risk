"""Command-line interface for Counter Risk maintainers and operators."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, cast

from counter_risk.config import WorkflowConfig, load_config
from counter_risk.io.discover import discover_workflow_inputs, resolve_discovery_selections
from counter_risk.logging import configure_logging
from counter_risk.pipeline import run_fixture_replay, run_pipeline_with_config
from counter_risk.runner_launch import (
    data_quality_status_label,
    resolve_run_folder_data_quality_color,
)
from counter_risk.runtime_paths import resolve_runtime_path


def _source_checkout_root() -> Path | None:
    module = Path(__file__).resolve()
    for parent in module.parents:
        if (parent / "pyproject.toml").is_file() and (
            parent / "src/counter_risk/cli/__init__.py"
        ).resolve() == module:
            return parent
    return None


def _resolved_cli_config_path(raw_path: Path, *, from_cwd: bool = False) -> Path:
    """Resolve a workflow config path for CLI ``run``.

    Args:
        raw_path: The path to resolve.
        from_cwd: If True, resolve relative paths from CWD. If False, resolve from
                   source/bundle location for built-in defaults.
    """

    if raw_path.is_absolute():
        return raw_path
    if from_cwd and raw_path.is_file():
        return raw_path.resolve()
    if getattr(sys, "frozen", False):
        return resolve_runtime_path(raw_path)
    if from_cwd:
        return raw_path.resolve()
    source_root = _source_checkout_root()
    return ((source_root or Path.cwd()) / raw_path).resolve()


_SETTINGS_DISCOVERY_MODE_KEY = "discovery_mode"
_SETTINGS_INPUT_ROOT_KEY = "input_root"
_SETTINGS_OUTPUT_ROOT_KEY = "output_root"
_SETTINGS_STRICT_POLICY_KEY = "strict_policy"
_SETTINGS_FORMATTING_PROFILE_KEY = "formatting_profile"
_PATH_SETTING_TO_CONFIG_FIELD: dict[str, str] = {
    "path_mosers_all_programs_xlsx": "mosers_all_programs_xlsx",
    "path_mosers_ex_trend_xlsx": "mosers_ex_trend_xlsx",
    "path_mosers_trend_xlsx": "mosers_trend_xlsx",
    "path_hist_all_programs_3yr_xlsx": "hist_all_programs_3yr_xlsx",
    "path_hist_ex_llc_3yr_xlsx": "hist_ex_llc_3yr_xlsx",
    "path_hist_llc_3yr_xlsx": "hist_llc_3yr_xlsx",
    "path_monthly_pptx": "monthly_pptx",
}
_KNOWN_RUNNER_SETTINGS = {
    _SETTINGS_DISCOVERY_MODE_KEY,
    _SETTINGS_INPUT_ROOT_KEY,
    _SETTINGS_OUTPUT_ROOT_KEY,
    _SETTINGS_STRICT_POLICY_KEY,
    _SETTINGS_FORMATTING_PROFILE_KEY,
    *_PATH_SETTING_TO_CONFIG_FIELD,
}


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI parser."""

    parser = argparse.ArgumentParser(prog="counter-risk")
    parser.add_argument(
        "--log-level",
        default="INFO",
        help=(
            "Logging level for this invocation (default: INFO). Accepts any standard "
            "level name, e.g. DEBUG, INFO, WARNING, ERROR."
        ),
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help=(
            "Optional path to also write JSON-formatted log records to, in addition to "
            "the console."
        ),
    )
    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser("run", help="Run the Counter Risk pipeline")
    run_parser.add_argument(
        "--fixture-replay",
        action="store_true",
        help="Run fixture replay mode to validate release bundle outputs.",
    )
    run_parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to workflow YAML config used by --fixture-replay mode.",
    )
    run_parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Output directory override for workflow-mode or --fixture-replay runs.",
    )
    run_parser.add_argument(
        "--as-of-date",
        "--as-of-month",
        dest="as_of_date",
        type=str,
        default=None,
        help="As-of reporting date in YYYY-MM-DD format.",
    )
    run_parser.add_argument(
        "--dry-run-discovery",
        action="store_true",
        help="List discovered workflow input candidates without executing the workflow.",
    )
    run_parser.add_argument(
        "--discover",
        action="store_true",
        help="Use input discovery to locate files, prompt for selection when multiple "
        "matches are found, and execute the workflow with discovered inputs.",
    )
    run_parser.add_argument(
        "--export-pdf",
        dest="export_pdf",
        action="store_true",
        default=None,
        help="Enable PDF export in workflow-mode runs.",
    )
    run_parser.add_argument(
        "--no-export-pdf",
        dest="export_pdf",
        action="store_false",
        default=None,
        help="Disable PDF export in workflow-mode runs.",
    )
    run_parser.add_argument(
        "--strict-policy",
        choices=("warn", "strict"),
        default=None,
        help="Override reconciliation.fail_policy for this run.",
    )
    run_parser.add_argument(
        "--formatting-profile",
        type=str,
        default=None,
        help=(
            "Numeric formatting profile (default, currency, accounting, plain) applied "
            "to historical append rows and CPRS-CH/CPRS-FCM table PNG renderers."
        ),
    )
    run_parser.add_argument(
        "--settings",
        type=Path,
        default=None,
        help="Path to runner settings JSON written by Runner.xlsm.",
    )
    run_parser.add_argument(
        "--report-date-override",
        default=None,
        help="Run-level audit reason permitting confirmed source report-date conflicts.",
    )
    run_parser.set_defaults(handler=_run_command)

    gui_parser = subparsers.add_parser("gui", help="Launch the Tkinter operator runner")
    gui_parser.add_argument(
        "--as-of-date",
        "--as-of-month",
        dest="as_of_date",
        type=str,
        default=date.today().isoformat(),
        help="As-of reporting date in YYYY-MM-DD format (normalized to month-end).",
    )
    gui_parser.add_argument(
        "--mode",
        choices=("all", "ex_trend", "trend"),
        default="all",
        help="Workflow mode to run from the GUI.",
    )
    gui_parser.add_argument(
        "--discovery-mode",
        choices=("manual", "discover"),
        default="manual",
        help="Default discovery behavior for GUI-run commands.",
    )
    gui_parser.add_argument(
        "--strict-policy",
        choices=("warn", "strict"),
        default="warn",
        help="Default reconciliation policy in the GUI.",
    )
    gui_parser.add_argument(
        "--formatting-profile",
        type=str,
        default="default",
        help="Default formatting profile shown in the GUI.",
    )
    gui_parser.add_argument(
        "--input-root",
        type=str,
        default="inputs",
        help="Default input root shown in the GUI.",
    )
    gui_parser.add_argument(
        "--output-root",
        type=str,
        default="runs",
        help="Default output root shown in the GUI.",
    )
    gui_parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional config override path for GUI runs.",
    )
    gui_parser.add_argument(
        "--dry-run-discovery",
        action="store_true",
        help="For --headless mode, run discovery dry-run and exit.",
    )
    gui_parser.add_argument(
        "--headless",
        action="store_true",
        help="Execute GUI logic without opening a window (for CI/smoke tests).",
    )
    gui_parser.set_defaults(handler=_gui_command)
    return parser


def _run_command(args: argparse.Namespace) -> int:
    try:
        runner_settings = _load_runner_settings(getattr(args, "settings", None))
    except ValueError as exc:
        print(f"Runner settings error: {exc}")
        return 2

    args.runner_settings = runner_settings

    if bool(getattr(args, "dry_run_discovery", False)):
        config = _load_config_with_runner_settings(args.config, runner_settings)
        as_of_date = _resolve_discovery_as_of_date(
            config=config,
            as_of_date=getattr(args, "as_of_date", None),
        )
        if as_of_date is None:
            print(
                "Discovery dry-run requires an as-of date. "
                "Set config.as_of_date or pass --as-of-date YYYY-MM-DD."
            )
            return 2

        print(_format_discovery_dry_run(config=config, as_of_date=as_of_date))
        return 0

    if bool(getattr(args, "discover", False)) or _runner_settings_enable_discovery(runner_settings):
        return _run_with_discovery(args)

    if bool(getattr(args, "fixture_replay", False)):
        run_dir = run_fixture_replay(config_path=args.config, output_dir=args.output_dir)
        print(f"Counter Risk fixture replay completed: {run_dir}")
        return 0

    return _run_workflow_mode(args)


def _gui_command(args: argparse.Namespace) -> int:
    from counter_risk.gui.runner import GuiRunState, execute_gui_run, launch_gui
    from counter_risk.runner_launch import format_gui_run_failure

    state = GuiRunState(
        as_of_date=cast(str, getattr(args, "as_of_date", date.today().isoformat())),
        run_mode=cast(str, getattr(args, "mode", "all")),
        discovery_mode=cast(str, getattr(args, "discovery_mode", "manual")),
        strict_policy=cast(str, getattr(args, "strict_policy", "warn")),
        formatting_profile=cast(str, getattr(args, "formatting_profile", "default")),
        input_root=cast(str, getattr(args, "input_root", "inputs")),
        output_root=cast(str, getattr(args, "output_root", "runs")),
        config_path=cast(Path | None, getattr(args, "config", None)),
    )

    def _run_callback(argv: list[str]) -> int:
        return int(main(argv))

    if bool(getattr(args, "headless", False)):
        try:
            result = execute_gui_run(
                state=state,
                runner=_run_callback,
                dry_run_discovery=bool(getattr(args, "dry_run_discovery", False)),
                cleanup_settings_file=True,
            )
        except Exception as exc:
            print(format_gui_run_failure(exit_code=1, message=str(exc)))
            return 1
        _print_run_folder_data_quality_verdict(
            cast(Path | None, getattr(result, "output_dir", None))
        )
        if result.exit_code == 0:
            print("Counter Risk GUI headless run completed.")
            return 0
        if result.error_message:
            print(result.error_message)
        else:
            print(f"Counter Risk GUI headless run failed with exit code {result.exit_code}.")
        return result.exit_code

    launch_gui(initial_state=state, runner=_run_callback)
    return 0


def _run_with_discovery(args: argparse.Namespace) -> int:
    """Run the workflow using auto-discovered inputs with interactive selection."""

    runner_settings = _runner_settings(args)
    config = _load_config_with_runner_settings(args.config, runner_settings)
    as_of_date = _resolve_discovery_as_of_date(
        config=config,
        as_of_date=getattr(args, "as_of_date", None),
    )
    if as_of_date is None:
        print(
            "Discovery mode requires an as-of date. "
            "Set config.as_of_date or pass --as-of-date YYYY-MM-DD."
        )
        return 2

    result = discover_workflow_inputs(config, as_of_date=as_of_date)

    # Show summary before prompting
    print(f"Discovering inputs for as-of date {as_of_date.isoformat()}...")
    has_gaps = False
    for input_name in sorted(result.matches_by_input):
        matches = result.matches_by_input[input_name]
        count = len(matches)
        if count == 0:
            print(f"  {input_name}: no matches found")
            has_gaps = True
        elif count == 1:
            print(f"  {input_name}: {matches[0].path}")
        else:
            print(f"  {input_name}: {count} matches (selection required)")

    # Resolve selections (auto-pick singles, prompt for multiples)
    selected = resolve_discovery_selections(result)

    if has_gaps:
        missing = [name for name, matches in result.matches_by_input.items() if not matches]
        print(f"\nWarning: no files discovered for: {', '.join(missing)}")
        print("Proceeding with config defaults for those inputs.")

    # Build an updated config with discovered paths overriding defaults
    overrides: dict[str, object] = {"as_of_date": as_of_date}
    strict_policy = _effective_strict_policy(args, runner_settings)
    if strict_policy:
        overrides["reconciliation"] = config.reconciliation.model_copy(
            update={"fail_policy": strict_policy}
        )
    export_pdf = getattr(args, "export_pdf", None)
    if export_pdf is not None:
        overrides["export_pdf"] = bool(export_pdf)
    for input_name, path in selected.items():
        if hasattr(config, input_name):
            overrides[input_name] = path
    updated_config = config.model_copy(update=overrides)
    formatting_profile = _effective_formatting_profile(args, runner_settings)

    config_dir = args.config.resolve().parent
    output_dir: Path | None = getattr(args, "output_dir", None)
    run_dir = run_pipeline_with_config(
        updated_config,
        config_dir=config_dir,
        output_dir=output_dir,
        formatting_profile=formatting_profile,
        **(
            {"report_date_override": args.report_date_override}
            if getattr(args, "report_date_override", None) is not None
            else {}
        ),
    )
    if formatting_profile:
        print(
            "Note: formatting profile applied to supported output formatters; "
            f"selected profile: {formatting_profile}"
        )

    _print_run_folder_data_quality_verdict(run_dir)
    print(f"\nCounter Risk discovery run completed: {run_dir}")
    return 0


def _resolve_discovery_as_of_date(*, config: WorkflowConfig, as_of_date: str | None) -> date | None:
    if as_of_date:
        return date.fromisoformat(as_of_date.strip())
    return config.as_of_date


def _run_workflow_mode(args: argparse.Namespace) -> int:
    """Run the full workflow pipeline using the provided config."""

    try:
        runner_settings = _runner_settings(args)
        config = _load_config_with_runner_settings(args.config, runner_settings)
        overrides: dict[str, object] = {}
        as_of_date_raw = cast(str | None, getattr(args, "as_of_date", None))
        if as_of_date_raw:
            overrides["as_of_date"] = date.fromisoformat(as_of_date_raw.strip())
        strict_policy = _effective_strict_policy(args, runner_settings)
        if strict_policy:
            overrides["reconciliation"] = config.reconciliation.model_copy(
                update={"fail_policy": strict_policy}
            )
        export_pdf = getattr(args, "export_pdf", None)
        if export_pdf is not None:
            overrides["export_pdf"] = bool(export_pdf)
        runtime_config = config.model_copy(update=overrides) if overrides else config
        formatting_profile = _effective_formatting_profile(args, runner_settings)
        run_dir = run_pipeline_with_config(
            runtime_config,
            config_dir=args.config.resolve().parent,
            output_dir=getattr(args, "output_dir", None),
            formatting_profile=formatting_profile,
            **(
                {"report_date_override": args.report_date_override}
                if getattr(args, "report_date_override", None) is not None
                else {}
            ),
        )
        if formatting_profile:
            print(
                "Note: formatting profile applied to supported output formatters; "
                f"selected profile: {formatting_profile}"
            )
        _print_run_folder_data_quality_verdict(run_dir)
        print(f"Counter Risk run completed: {run_dir}")
        return 0
    except Exception as exc:
        output_dir = cast(Path | None, getattr(args, "output_dir", None))
        if output_dir is not None:
            _print_run_folder_data_quality_verdict(output_dir)
        print(f"Counter Risk run failed: {exc}")
        return 1


def _print_run_folder_data_quality_verdict(run_dir: Path | None) -> None:
    if run_dir is None:
        return
    label = data_quality_status_label(resolve_run_folder_data_quality_color(run_dir))
    if label:
        print(f"Data quality: {label}")


def _format_discovery_dry_run(*, config: WorkflowConfig, as_of_date: date) -> str:
    result = discover_workflow_inputs(config, as_of_date=as_of_date)
    lines = [f"Discovery dry-run for as-of date {as_of_date.isoformat()}"]
    for input_name in sorted(result.matches_by_input):
        matches = result.matches_by_input[input_name]
        lines.append(f"- {input_name}: {len(matches)} match(es)")
        for match in matches:
            lines.append(f"  {match.path}")
    return "\n".join(lines)


def _load_runner_settings(settings_path: Path | None) -> dict[str, str]:
    if settings_path is None:
        return {}

    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"unable to read settings file '{settings_path}': {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"settings file '{settings_path}' is not valid JSON: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError(f"settings file '{settings_path}' must contain a JSON object.")

    normalized: dict[str, str] = {}
    for key in _KNOWN_RUNNER_SETTINGS:
        value = raw.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                normalized[key] = stripped
    return normalized


def _runner_settings(args: argparse.Namespace) -> dict[str, str]:
    return cast(dict[str, str], getattr(args, "runner_settings", {}))


def _effective_strict_policy(args: argparse.Namespace, settings: dict[str, str]) -> str | None:
    strict_policy = cast(str | None, getattr(args, "strict_policy", None))
    if strict_policy:
        return strict_policy
    configured = settings.get(_SETTINGS_STRICT_POLICY_KEY)
    if configured in {"warn", "strict"}:
        return configured
    return None


def _effective_formatting_profile(args: argparse.Namespace, settings: dict[str, str]) -> str | None:
    formatting_profile = cast(str | None, getattr(args, "formatting_profile", None))
    if formatting_profile:
        return formatting_profile
    return settings.get(_SETTINGS_FORMATTING_PROFILE_KEY)


def _runner_settings_enable_discovery(settings: dict[str, str]) -> bool:
    return settings.get(_SETTINGS_DISCOVERY_MODE_KEY, "").strip().casefold() == "discover"


def _load_config_with_runner_settings(
    config_path: Path, settings: dict[str, str]
) -> WorkflowConfig:
    config = load_config(config_path)
    overrides: dict[str, Any] = {}

    output_root = settings.get(_SETTINGS_OUTPUT_ROOT_KEY)
    if output_root:
        overrides["output_root"] = Path(output_root)

    input_root = settings.get(_SETTINGS_INPUT_ROOT_KEY)
    if input_root:
        input_root_path = Path(input_root)
        configured_roots = dict(config.input_discovery.directory_roots)
        if configured_roots:
            overrides["input_discovery"] = config.input_discovery.model_copy(
                update={"directory_roots": dict.fromkeys(sorted(configured_roots), input_root_path)}
            )
        else:
            overrides["input_discovery"] = config.input_discovery.model_copy(
                update={
                    "directory_roots": {
                        "monthly_inputs": input_root_path,
                        "historical_inputs": input_root_path,
                        "template_inputs": input_root_path,
                    }
                }
            )

    for setting_key, config_field in _PATH_SETTING_TO_CONFIG_FIELD.items():
        path_value = settings.get(setting_key)
        if path_value:
            overrides[config_field] = Path(path_value)

    if not overrides:
        return config
    return config.model_copy(update=overrides)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""

    parser = build_parser()
    args = parser.parse_args(argv)

    if getattr(args, "command", None) == "run":
        config_arg = cast(Path | None, getattr(args, "config", None))
        if config_arg is None:
            args.config = _resolved_cli_config_path(Path("config/fixture_replay.yml"))
        else:
            args.config = _resolved_cli_config_path(config_arg, from_cwd=True)

    # Configure logging exactly once, here, before any subcommand dispatch. Every
    # subcommand reaches this line -- including `gui`, which is how the packaged
    # executable launches (release.spec builds src/counter_risk/cli/__main__.py, which
    # calls this function). Until this call existed the root logger had no handler at
    # runtime, so every `debug` and `info` record in the package emitted nothing and
    # JsonFormatter never formatted a single production record.
    #
    # Deliberately NOT done at import time or in a library module: that would make
    # handler installation a side effect of importing counter_risk, which breaks test
    # isolation and any host embedding the package.
    configure_logging(log_level=args.log_level, log_file=args.log_file)

    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0
    command_handler = cast(Callable[[argparse.Namespace], int], handler)
    return command_handler(args)
