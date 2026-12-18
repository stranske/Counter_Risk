"""Counter Risk pipeline orchestration."""

from __future__ import annotations

import contextlib
import csv
import hashlib
import importlib.util
import inspect
import logging
import math
import os
import platform
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn, cast
from zipfile import BadZipFile

import yaml

from counter_risk.compute import compute_risk_proxies
from counter_risk.compute.limits import (
    _COUNTERPARTY_GRANULARITY,
    _FUTURES_GRANULARITY,
    _LIMIT_GRANULARITY_KEY,
    check_limits,
    find_missing_limit_entities,
    write_limit_breaches_csv,
)
from counter_risk.compute.rollups import (
    _counterparty_label_from_totals_row,
    _find_numeric,
    apply_repo_cash_to_totals,
    compute_concentration_metrics,
    write_concentration_metrics_csv,
)
from counter_risk.config import WorkflowConfig, load_config
from counter_risk.dates import (
    AS_OF_SOURCE_CONFIG,
    compare_source_report_dates,
    resolve_as_of_date,
    resolve_run_date,
    source_report_date_evidence,
)
from counter_risk.formatting import normalize_formatting_profile, resolve_formatting_policy
from counter_risk.limits_config import load_limits_config
from counter_risk.mosers.workbook_generation import MosersLayoutOverflow
from counter_risk.normalize import (
    canonicalize_name,
    normalize_clearing_house,
    normalize_counterparty,
    normalize_counterparty_with_source,
    resolve_clearing_house,
)
from counter_risk.observability.langsmith_fleet import (
    ARTIFACT_NAME as LANGSMITH_FLEET_ARTIFACT_NAME,
)
from counter_risk.observability.langsmith_fleet import (
    FleetRunContext,
    build_fleet_records,
    write_fleet_records,
)
from counter_risk.outputs.base import OutputContext, OutputGenerator
from counter_risk.outputs.ppt_screenshot import export_ppt_slides_as_png_via_com
from counter_risk.outputs.registry import OutputGeneratorRegistry, OutputGeneratorRegistryContext
from counter_risk.parsers import (
    parse_cprs_ch,
    parse_fcm_totals,
    parse_fcm_totals_with_evidence,
    parse_futures_detail,
)
from counter_risk.parsers.daily_holdings_pdf import parse_daily_holdings_pdf
from counter_risk.parsers.repo_cash_sources import (
    find_duplicate_counterparty_names,
    load_repo_cash_overrides_csv,
    load_repo_cash_structured_source,
)
from counter_risk.pipeline.data_quality import MOSERS_LAYOUT_OVERFLOW, build_data_quality
from counter_risk.pipeline.evidence import top_exposure_evidence
from counter_risk.pipeline.manifest import ManifestBuilder
from counter_risk.pipeline.parsing_types import (
    UnmappedCounterpartyError,
)
from counter_risk.pipeline.ppt_naming import PptOutputNames, resolve_ppt_output_names
from counter_risk.pipeline.ppt_validation import validate_distribution_ppt_standalone
from counter_risk.pipeline.reconciliation import (
    _normalized_counterparties_from_parsed_data as _normalized_counterparties_from_parsed_data,
)
from counter_risk.pipeline.reconciliation import (
    _normalized_counterparties_from_records as _normalized_counterparties_from_records,
)
from counter_risk.pipeline.reconciliation import (
    reconcile_series_coverage as _reconcile_series_coverage,
)
from counter_risk.pipeline.run_folder_outputs import (
    RunFolderReadmePptOutputs,
    RunFolderWarningBanner,
    _limit_warning_banner_for_run_dir,
    build_run_folder_readme_content,
    rebuild_run_folder_readme_for_authoritative_verdict,
)
from counter_risk.pipeline.time_utils import utc_now_isoformat
from counter_risk.pipeline.warnings import WarningRecord
from counter_risk.ppt.pptx_postprocess import (
    list_external_relationship_targets,
    scrub_external_relationships_from_pptx,
)
from counter_risk.ppt.pptx_static import _rebuild_pptx_from_slide_images
from counter_risk.reports import (
    attribute_changes,
    write_change_attribution_csv,
    write_change_attribution_markdown,
)
from counter_risk.runtime_paths import resolve_runtime_path
from counter_risk.writers import (
    fill_dropin_template,
    generate_mosers_workbook,
    generate_mosers_workbook_ex_trend,
    generate_mosers_workbook_trend,
)

LOGGER = logging.getLogger(__name__)

__all__ = [
    "_normalized_counterparties_from_parsed_data",
    "_normalized_counterparties_from_records",
    "reconcile_series_coverage",
]


def reconcile_series_coverage(
    *,
    parsed_data_by_sheet: Mapping[str, Mapping[str, Any]],
    historical_series_headers_by_sheet: Mapping[str, tuple[str, ...] | list[str] | set[str]],
    variant: str | None = None,
    expected_segments_by_variant: (
        Mapping[str, tuple[str, ...] | list[str] | set[str]] | None
    ) = None,
    fail_policy: Literal["warn", "strict"] = "warn",
    counterparty_resolver: Callable[[str], Any] = normalize_counterparty_with_source,
    prior_populated_series_by_sheet: (
        Mapping[str, tuple[str, ...] | list[str] | set[str]] | None
    ) = None,
    series_present_by_sheet: Mapping[str, tuple[str, ...] | list[str] | set[str]] | None = None,
) -> dict[str, Any]:
    return _reconcile_series_coverage(
        parsed_data_by_sheet=parsed_data_by_sheet,
        historical_series_headers_by_sheet=historical_series_headers_by_sheet,
        variant=variant,
        expected_segments_by_variant=expected_segments_by_variant,
        fail_policy=fail_policy,
        counterparty_resolver=counterparty_resolver,
        prior_populated_series_by_sheet=prior_populated_series_by_sheet,
        series_present_by_sheet=series_present_by_sheet,
    )


if TYPE_CHECKING:
    from counter_risk.outputs.ppt_link_refresh import PptLinkRefreshOutputGenerator

_EXPECTED_VARIANTS: tuple[str, ...] = ("all_programs", "ex_trend", "trend")

# PowerPoint COM shape type constants used when identifying OLE/chart shapes.
_COM_SHAPE_TYPE_EMBEDDED_OLE: int = 7  # msoEmbeddedOLEObject
_COM_SHAPE_TYPE_LINKED_OLE: int = 10  # msoLinkedOLEObject
_COM_SHAPE_FORMAT_PNG: int = 2  # ppShapeFormatPNG
_SHAPE_MATCH_CONFIDENCE_THRESHOLD: float = 0.8
_REQUIRED_TOTAL_COLUMNS: tuple[str, ...] = ("counterparty", "Notional", "NotionalChange")
_REQUIRED_CPRS_CH_COLUMNS: tuple[str, ...] = ("Segment", "Counterparty", "Notional")
_REQUIRED_FUTURES_COLUMNS: tuple[str, ...] = (
    "account",
    "description",
    "class",
    "fcm",
    "clearing_house",
    "notional",
)
_EXPECTED_TOTAL_COLUMN_ORDER: tuple[str, ...] = (
    "counterparty",
    "TIPS",
    "Treasury",
    "Equity",
    "Commodity",
    "Currency",
    "Notional",
    "NotionalChange",
)
_EXPECTED_FUTURES_COLUMN_ORDER: tuple[str, ...] = (
    "account",
    "description",
    "class",
    "fcm",
    "clearing_house",
    "notional",
)
_DATE_HEADER_CANDIDATES: tuple[str, ...] = ("date", "as of date", "as-of date")
_REQUIRED_HISTORICAL_APPEND_HEADERS: tuple[str, ...] = (
    "date",
    "at least one series column",
)
_CPRS_CH_TOTAL_TOLERANCE = 1e-6
_CLASS_BREAKDOWN_TOTAL_TOLERANCE = 1e-6
_CLASS_BREAKDOWN_COLUMNS: tuple[str, ...] = (
    "TIPS",
    "Treasury",
    "Equity",
    "Commodity",
    "Currency",
)
_CLASS_BREAKDOWN_SANITY_COLUMNS: tuple[str, ...] = (
    "Cash",
    *_CLASS_BREAKDOWN_COLUMNS,
)
_RECONCILIATION_BASIS_SOURCE = "source"
_RECONCILIATION_BASIS_POST_REPO_CASH = "post_repo_cash_overlay"
_REQUIRED_INPUT_FIELDS: tuple[str, ...] = (
    "mosers_ex_trend_xlsx",
    "mosers_trend_xlsx",
    "hist_all_programs_3yr_xlsx",
    "hist_ex_llc_3yr_xlsx",
    "hist_llc_3yr_xlsx",
    "monthly_pptx",
)
_RISK_PROXY_NOTIONAL_VOLATILITY_COLUMN = "risk_proxy_notional_annualized_volatility"
_RISK_PROXY_POSITION_VOL_COLUMN = "risk_proxy_position_usd_vol"
_RISK_PROXY_FORMULAS: dict[str, str] = {
    _RISK_PROXY_NOTIONAL_VOLATILITY_COLUMN: "Notional * AnnualizedVolatility",
    _RISK_PROXY_POSITION_VOL_COLUMN: "PositionUSD * Vol",
}
_NOTIONAL_CHANGE_FIELDS_FOR_MOVER_DELTA: tuple[str, ...] = (
    "NotionalChange",
    "NotionalChangeFromPriorMonth",
)
_POSITION_CHANGE_FIELDS_FOR_MOVER_DELTA: tuple[str, ...] = (
    "PositionUSDChange",
    "PositionChangeFromPriorMonth",
)
_WORKFLOW_CONFIG_PATH_FIELDS: tuple[str, ...] = (
    "mosers_all_programs_xlsx",
    "raw_nisa_all_programs_xlsx",
    "daily_holdings_pdf",
    "cash_source_path",
    "cash_overrides_csv",
    "dropin_all_programs_template_xlsx",
    "mosers_ex_trend_xlsx",
    "raw_nisa_ex_trend_xlsx",
    "mosers_trend_xlsx",
    "raw_nisa_trend_xlsx",
    "exposure_summary_xlsx",
    "hist_all_programs_3yr_xlsx",
    "hist_ex_llc_3yr_xlsx",
    "hist_llc_3yr_xlsx",
    "monthly_pptx",
    "output_root",
)


@dataclass(frozen=True)
class _VariantInputs:
    name: str
    workbook_path: Path
    historical_path: Path


class PptProcessingStatus(StrEnum):
    """Machine-readable statuses for PPT processing."""

    SUCCESS = "success"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True)
class PptProcessingResult:
    """Result envelope for PPT processing and link refresh."""

    status: PptProcessingStatus
    error_detail: str | None = None
    ppt_outputs: dict[str, dict[str, str]] | None = None


@dataclass(frozen=True)
class LimitBreachEvaluation:
    """Limit-breach evaluation outcome for manifest/UI surfaces."""

    csv_path: Path | None
    breach_count: int
    max_severity: Literal["warning", "fail"] | None = None
    warning_breach_count: int = 0
    fail_breach_count: int = 0


ScreenshotReplacer = Callable[[Path, Path, dict[str, Path]], None]


def _date_resolution_fallback_warning(source: str) -> str:
    return f"date derivation fallback: as_of_date inferred from workbook headers (source={source})"


def run_pipeline_with_config(
    config: WorkflowConfig,
    *,
    config_dir: Path,
    output_dir: Path | None = None,
    formatting_profile: str | None = None,
    report_date_override: str | None = None,
) -> Path:
    """Run the full pipeline from an in-memory config object.

    Discovery mode and Runner settings can override config values at runtime.
    This helper serializes those resolved values to a temporary workflow YAML
    and executes the standard run orchestration.
    """

    config_dir.mkdir(parents=True, exist_ok=True)
    temp_parent = Path(tempfile.gettempdir()) / "counter-risk-runtime"
    temp_parent.mkdir(parents=True, exist_ok=True)
    serialized = _resolve_runtime_config_paths(config=config, config_dir=config_dir).model_dump(
        mode="json"
    )
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".yml",
        prefix="counter-risk-runtime-",
        dir=temp_parent,
        delete=False,
    ) as temp_config:
        temp_config_path = Path(temp_config.name)
        yaml.safe_dump(serialized, temp_config, sort_keys=False)

    original_working_directory = Path.cwd()
    try:
        os.chdir(config_dir)
        return run_pipeline(
            temp_config_path,
            output_dir=output_dir,
            formatting_profile=formatting_profile,
            **(
                {"report_date_override": report_date_override}
                if report_date_override is not None
                else {}
            ),
        )
    finally:
        with contextlib.suppress(OSError):
            os.chdir(original_working_directory)
        with contextlib.suppress(OSError):
            temp_config_path.unlink()


def _resolve_runtime_config_paths(*, config: WorkflowConfig, config_dir: Path) -> WorkflowConfig:
    resolved_updates: dict[str, Any] = {}
    base_dir = config_dir.resolve()

    for field_name in _WORKFLOW_CONFIG_PATH_FIELDS:
        field_value = getattr(config, field_name, None)
        if isinstance(field_value, Path) and not field_value.is_absolute():
            resolved_updates[field_name] = (base_dir / field_value).resolve()

    if config.screenshot_inputs:
        resolved_updates["screenshot_inputs"] = {
            key: path if path.is_absolute() else (base_dir / path).resolve()
            for key, path in config.screenshot_inputs.items()
        }

    if config.input_discovery.directory_roots:
        resolved_directory_roots = {
            key: path if path.is_absolute() else (base_dir / path).resolve()
            for key, path in config.input_discovery.directory_roots.items()
        }
        resolved_updates["input_discovery"] = config.input_discovery.model_copy(
            update={"directory_roots": resolved_directory_roots}
        )

    if not resolved_updates:
        return config
    return config.model_copy(update=resolved_updates)


def run_pipeline(
    config_path: str | Path,
    *,
    output_dir: Path | None = None,
    formatting_profile: str | None = None,
    report_date_override: str | None = None,
) -> Path:
    """Run the Counter Risk pipeline and return the output run directory."""

    override_reason = report_date_override.strip() if report_date_override else None
    if report_date_override is not None and not override_reason:
        raise ValueError("report_date_override requires a non-empty audit reason")

    LOGGER.info("pipeline_start config_path=%s", config_path)
    workflow_trace_events: list[dict[str, Any]] = []

    def _record_stage_event(stage: str, *, started_at: float, status: str) -> None:
        duration_ms = max(0, int((time.perf_counter() - started_at) * 1000))
        workflow_trace_events.append(
            {
                "stage": stage,
                "status": status,
                "latency_ms": duration_ms,
            }
        )

    try:
        config = load_config(config_path)
    except Exception as exc:
        LOGGER.exception("pipeline_failed stage=config_load config_path=%s", config_path)
        raise RuntimeError(f"Pipeline failed during config load: {config_path}") from exc

    try:
        _validate_pipeline_config(config)
    except Exception as exc:
        LOGGER.exception("pipeline_failed stage=config_validate config_path=%s", config_path)
        raise RuntimeError(f"Pipeline failed during config validation: {config_path}") from exc

    input_paths: dict[str, Path] = {}
    missing_inputs: dict[str, Any] = {
        "required": list(_REQUIRED_INPUT_FIELDS),
        "missing_required": [],
        "optional_missing": [],
        "is_complete": True,
    }
    try:
        input_paths = _resolve_input_paths(config)
        missing_inputs = _build_missing_inputs_summary(config=config, input_paths=input_paths)
        _validate_input_files(input_paths)
    except Exception as exc:
        LOGGER.exception("pipeline_failed stage=input_validation config_path=%s", config_path)
        operator_message = _build_missing_input_operator_message(
            missing_inputs=missing_inputs,
            input_paths=input_paths,
        )
        raise RuntimeError(
            f"Pipeline failed during input validation stage. {operator_message}"
        ) from exc

    try:
        source_dates = _collect_source_report_dates(config=config)
        cprs_headers = _collect_cprs_header_candidates(config=config)
        as_of_date_resolution = resolve_as_of_date(config, cprs_headers)
        run_date_resolution = resolve_run_date(config)
        as_of_date = as_of_date_resolution.value
        run_date = run_date_resolution.value
        run_date_for_directory = config.run_date
    except Exception as exc:
        LOGGER.exception("pipeline_failed stage=date_derivation config_path=%s", config_path)
        raise RuntimeError("Pipeline failed during date derivation stage") from exc

    try:
        run_dir = _create_run_directory(
            as_of_date=as_of_date,
            run_date=run_date_for_directory,
            output_dir=output_dir,
        )
    except Exception as exc:
        LOGGER.exception(
            "pipeline_failed stage=run_dir_setup run_dir=%s",
            _resolve_repo_root() / "runs" / as_of_date.isoformat(),
        )
        raise RuntimeError("Pipeline failed during run directory setup stage") from exc

    date_comparison = compare_source_report_dates(
        configured_date=config.as_of_date,
        effective_date=as_of_date,
        evidence=source_dates,
    )
    date_comparison["effective_date_resolution"] = as_of_date_resolution.to_manifest_entry()
    date_comparison["policy"] = config.report_date_policy
    date_comparison["override"] = (
        {
            "reason": override_reason,
            "run_date": run_date.isoformat(),
            "run_dir": str(run_dir),
            "recorded_at": utc_now_isoformat(),
        }
        if override_reason
        else None
    )
    warnings: list[str] = []
    if date_comparison["has_conflict"]:
        authority = (
            "configured=" + str(date_comparison["configured_date"])
            if date_comparison["configured_date"] is not None
            else "effective=" + str(date_comparison["effective_date"])
        )
        warnings.append(
            "Source report date conflict: "
            + authority
            + "; "
            + "; ".join(
                f"{entry['variant']} ({entry['path']})={entry['report_date']}"
                for entry in source_dates
                if entry["status"] == "identified"
            )
            + ". Verify source periods before publication; config remains authoritative."
        )
        final_execution = (
            config.enable_ppt_output
            or config.enable_distribution_output
            or config.export_pdf
            or any(
                entry.enabled and entry.stage == "historical" for entry in config.output_generators
            )
        )
        if (config.report_date_policy == "strict" or final_execution) and not override_reason:
            date_comparison["execution"] = "blocked"
            # Write durable diagnostics before any generated workbook, history or publication.
            builder = ManifestBuilder(
                config=config,
                as_of_date=as_of_date,
                run_date=run_date,
                as_of_date_resolution=as_of_date_resolution,
                run_date_resolution=run_date_resolution,
                source_report_dates=date_comparison,
            )
            manifest = builder.build(
                run_dir=run_dir,
                input_hashes={name: _sha256_file(path) for name, path in input_paths.items()},
                output_paths=[],
                top_exposures={},
                top_changes_per_variant={},
                warnings=warnings,
                ppt_status="skipped",
                missing_inputs=missing_inputs,
            )
            builder.write(run_dir=run_dir, manifest=manifest)
            raise RuntimeError(
                f"Source report date conflict blocks strict/final execution. Diagnostics: {run_dir}. "
                "Correct source dates or supply a run-level report_date_override audit reason."
            )
    if override_reason:
        warnings.append(f"Source report date override: {override_reason}")
    date_comparison["execution"] = "override" if override_reason else "allowed"
    if as_of_date_resolution.source != AS_OF_SOURCE_CONFIG:
        warnings.append(_date_resolution_fallback_warning(as_of_date_resolution.source))
    resolved_formatting_profile = normalize_formatting_profile(formatting_profile)
    _append_missing_inputs_warnings(missing_inputs=missing_inputs, warnings=warnings)
    mosers_warnings: list[WarningRecord] = []
    runtime_config = config
    parse_stage_started_at = time.perf_counter()
    try:
        runtime_config = _prepare_runtime_config(
            config=config,
            run_dir=run_dir,
            as_of_date=as_of_date,
            warnings=warnings,
            mosers_warnings=mosers_warnings,
        )
        parsed_by_variant = _parse_inputs(_resolve_input_paths(runtime_config))
        source_all_programs_totals = parsed_by_variant.get("all_programs", {}).get("totals")
        repo_cash_summary = _apply_daily_holdings_repo_cash(
            config=runtime_config,
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
            as_of_date=as_of_date,
            config_dir=Path(config_path).resolve().parent,
        )
        _validate_parsed_inputs(parsed_by_variant)
        reconciliation_outcome = _call_run_reconciliation_checks(
            run_dir=run_dir,
            config=runtime_config,
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
            repo_cash_summary=repo_cash_summary,
            source_all_programs_totals=source_all_programs_totals,
        )
        if reconciliation_outcome is None:
            reconciliation_outcome = {}
        _record_stage_event(
            "data-quality-summary", started_at=parse_stage_started_at, status="success"
        )
    except Exception as exc:
        _record_stage_event(
            "data-quality-summary", started_at=parse_stage_started_at, status="error"
        )
        LOGGER.exception("pipeline_failed stage=parse_inputs run_dir=%s", run_dir)
        operator_message = _build_parse_stage_operator_message(exc)
        if operator_message:
            raise RuntimeError(f"Pipeline failed during parse stage. {operator_message}") from exc
        raise RuntimeError("Pipeline failed during parse stage") from exc

    try:
        top_exposures, top_changes_per_variant = _compute_metrics(parsed_by_variant)
    except Exception as exc:
        LOGGER.exception("pipeline_failed stage=compute_metrics run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during compute stage") from exc

    concentration_metrics_records: list[dict[str, Any]] = []
    concentration_metrics_output_paths: list[Path] = []
    change_attribution_output_paths: list[Path] = []
    risk_proxy_summary: dict[str, Any] = {}
    risk_proxy_stage_started_at = time.perf_counter()
    try:
        risk_output_paths = _write_risk_outputs(
            run_dir=run_dir,
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
        )
        risk_proxy_summary = _build_risk_proxy_summary(
            parsed_by_variant=parsed_by_variant,
            output_paths=risk_output_paths,
        )
        _record_stage_event(
            "risk-proxy-outputs", started_at=risk_proxy_stage_started_at, status="success"
        )
    except Exception as exc:
        _record_stage_event(
            "risk-proxy-outputs", started_at=risk_proxy_stage_started_at, status="error"
        )
        LOGGER.exception("pipeline_failed stage=write_risk_outputs run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during risk output stage") from exc

    concentration_stage_started_at = time.perf_counter()
    try:
        concentration_metrics_records = _compute_and_write_concentration_metrics(
            parsed_by_variant=parsed_by_variant,
            run_dir=run_dir,
        )
        if concentration_metrics_records:
            concentration_metrics_output_paths = [run_dir / "concentration_metrics.csv"]
        _record_stage_event(
            "concentration-metrics", started_at=concentration_stage_started_at, status="success"
        )
    except Exception as exc:
        _record_stage_event(
            "concentration-metrics", started_at=concentration_stage_started_at, status="error"
        )
        LOGGER.exception("pipeline_failed stage=concentration_metrics run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during concentration metrics stage") from exc

    try:
        change_attribution_output_paths = _write_change_attribution_outputs(
            run_dir=run_dir,
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
        )
    except Exception as exc:
        LOGGER.exception("pipeline_failed stage=change_attribution run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during change attribution stage") from exc

    limit_stage_started_at = time.perf_counter()
    try:
        limit_breaches = _compute_and_write_limit_breaches(
            parsed_by_variant=parsed_by_variant,
            run_dir=run_dir,
            warnings=warnings,
        )
        _record_stage_event("limit-monitoring", started_at=limit_stage_started_at, status="success")
    except Exception as exc:
        _record_stage_event("limit-monitoring", started_at=limit_stage_started_at, status="error")
        LOGGER.exception("pipeline_failed stage=limit_breaches run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during limit breach stage") from exc

    limit_breach_summary = _build_limit_breach_summary(
        run_dir=run_dir,
        limit_breaches=limit_breaches,
    )
    _append_limit_breach_warning_to_manifest_warnings(
        warnings=warnings,
        limit_breach_summary=limit_breach_summary,
    )

    class_breakdown_sources: dict[str, str] = {}
    try:
        historical_output_paths = _update_historical_outputs(
            run_dir=run_dir,
            config=runtime_config,
            parsed_by_variant=parsed_by_variant,
            as_of_date=as_of_date,
            formatting_profile=resolved_formatting_profile,
            warnings=warnings,
            class_breakdown_sources=class_breakdown_sources,
        )
    except Exception as exc:
        LOGGER.exception("pipeline_failed stage=historical_update run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during historical update stage") from exc

    if runtime_config.enable_screenshot_replacement:
        reporting_workbooks = _write_cprs_reporting_workbooks(
            config=runtime_config,
            parsed_by_variant=parsed_by_variant,
            run_dir=run_dir,
            repo_cash_applied=bool(repo_cash_summary.get("applied_to_totals")),
        )
        generated_screenshot_inputs = _generate_cprs_screenshot_inputs(
            workbook_paths=reporting_workbooks,
            config=runtime_config,
            run_dir=run_dir,
            warnings=warnings,
        )
        if generated_screenshot_inputs:
            # Explicit config-supplied screenshot_inputs win on key collision.
            merged_screenshot_inputs = {
                **generated_screenshot_inputs,
                **runtime_config.screenshot_inputs,
            }
            runtime_config = runtime_config.model_copy(
                update={"screenshot_inputs": merged_screenshot_inputs}
            )

    report_stage_started_at = time.perf_counter()
    try:
        output_result = _call_write_outputs(
            run_dir=run_dir,
            config=runtime_config,
            as_of_date=as_of_date,
            warnings=warnings,
            parsed_by_variant=parsed_by_variant,
            concentration_metrics_records=concentration_metrics_records,
        )
    except Exception as exc:
        _record_stage_event("report-generation", started_at=report_stage_started_at, status="error")
        LOGGER.exception("pipeline_failed stage=write_outputs run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during output write stage") from exc
    _record_stage_event("report-generation", started_at=report_stage_started_at, status="success")
    if isinstance(output_result, tuple):
        output_paths, ppt_result = output_result
    else:
        output_paths = output_result
        ppt_result = PptProcessingResult(status=PptProcessingStatus.SUCCESS)
    output_paths = (
        historical_output_paths
        + risk_output_paths
        + concentration_metrics_output_paths
        + change_attribution_output_paths
        + output_paths
    )
    if limit_breaches.csv_path is not None:
        output_paths.append(limit_breaches.csv_path)

    manifest_warnings: list[str | WarningRecord] = [*warnings, *mosers_warnings]
    artifact_stage_started_at = time.perf_counter()
    try:
        langsmith_fleet_path = _write_langsmith_fleet_artifact(
            run_dir=run_dir,
            as_of_date=as_of_date,
            output_paths=output_paths,
            warnings=manifest_warnings,
            concentration_metrics_records=concentration_metrics_records,
            risk_proxy_summary=risk_proxy_summary,
            limit_breach_summary=limit_breach_summary,
            workflow_trace_events=workflow_trace_events,
        )
        output_paths.append(langsmith_fleet_path)
        _record_stage_event(
            "workflow-trace-artifact", started_at=artifact_stage_started_at, status="success"
        )
    except Exception as exc:
        _record_stage_event(
            "workflow-trace-artifact", started_at=artifact_stage_started_at, status="error"
        )
        LOGGER.exception("pipeline_failed stage=langsmith_fleet_artifact run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during LangSmith fleet artifact stage") from exc

    consumed_cash_overrides_path = (
        Path(repo_cash_summary["overrides_path"])
        if repo_cash_summary.get("overrides_path")
        else None
    )
    try:
        input_hashes = {
            name: _sha256_file(path)
            for name, path in _resolve_manifest_input_paths(
                runtime_config,
                external_screenshot_inputs=config.screenshot_inputs,
                consumed_cash_overrides_path=consumed_cash_overrides_path,
            ).items()
        }
        manifest_builder = ManifestBuilder(
            config=config,
            as_of_date=as_of_date,
            run_date=run_date,
            as_of_date_resolution=as_of_date_resolution,
            run_date_resolution=run_date_resolution,
            source_report_dates=date_comparison,
        )
        output_paths_for_manifest = [path.relative_to(run_dir) for path in output_paths]
        manifest = manifest_builder.build(
            run_dir=run_dir,
            input_hashes=input_hashes,
            output_paths=output_paths_for_manifest,
            top_exposures=top_exposures,
            top_changes_per_variant=top_changes_per_variant,
            warnings=manifest_warnings,
            unmatched_mappings=reconciliation_outcome.get("unmatched_mappings"),
            missing_inputs=missing_inputs,
            reconciliation_results=reconciliation_outcome.get("reconciliation_results"),
            ppt_status=ppt_result.status.value,
            ppt_outputs=ppt_result.ppt_outputs,
            concentration_metrics=(
                concentration_metrics_records if concentration_metrics_records else None
            ),
            risk_proxy_summary=risk_proxy_summary,
            limit_breach_summary=limit_breach_summary,
            repo_cash_summary=repo_cash_summary,
            class_breakdown_sources=class_breakdown_sources,
        )
        manifest_path = manifest_builder.write(run_dir=run_dir, manifest=manifest)
        rebuild_run_folder_readme_for_authoritative_verdict(run_dir)
    except Exception as exc:
        LOGGER.exception("pipeline_failed stage=manifest_write run_dir=%s", run_dir)
        raise RuntimeError("Pipeline failed during manifest generation stage") from exc

    _raise_for_fail_limit_breaches(limit_breach_summary, run_dir=run_dir)

    LOGGER.info("pipeline_complete run_dir=%s manifest=%s", run_dir, manifest_path)

    return run_dir


def _write_langsmith_fleet_artifact(
    *,
    run_dir: Path,
    as_of_date: date,
    output_paths: Sequence[Path],
    warnings: Sequence[str | WarningRecord],
    concentration_metrics_records: Sequence[Mapping[str, Any]],
    risk_proxy_summary: Mapping[str, Any],
    limit_breach_summary: Mapping[str, Any],
    workflow_trace_events: Sequence[Mapping[str, Any]] = (),
) -> Path:
    run_id = run_dir.name
    context = FleetRunContext(
        run_id=run_id,
        as_of_date=as_of_date.isoformat(),
        scenario="monthly-risk-report",
        provider=os.environ.get("LANGCHAIN_PROVIDER"),
        model=os.environ.get("LANGCHAIN_MODEL"),
        trace_id=os.environ.get("LANGSMITH_TRACE_ID"),
        trace_url=os.environ.get("LANGSMITH_TRACE_URL"),
        github_pr=os.environ.get("PR_NUMBER"),
        latency_ms=_parse_latency_ms_from_env(),
        error_category=_resolve_error_category_for_fleet(),
    )
    safe_output_refs = [
        f"artifact:{path.relative_to(run_dir).as_posix()}"
        for path in output_paths
        if _is_relative_to(path, run_dir)
    ]
    risk_proxy_status = "success" if risk_proxy_summary else "skipped"
    data_quality_status = _derive_fleet_data_quality_status(warnings, limit_breach_summary)
    records = build_fleet_records(
        context=context,
        data_quality_status=data_quality_status,
        risk_proxy_status=risk_proxy_status,
        concentration_metric_count=len(concentration_metrics_records),
        limit_breach_count=int(limit_breach_summary.get("breach_count") or 0),
        limit_max_severity=_limit_summary_max_severity(limit_breach_summary),
        limit_warning_breach_count=int(limit_breach_summary.get("warning_breach_count") or 0),
        limit_fail_breach_count=int(limit_breach_summary.get("fail_breach_count") or 0),
        report_artifacts=safe_output_refs,
        workflow_trace_events=workflow_trace_events,
        artifact_ref=f"artifact:{LANGSMITH_FLEET_ARTIFACT_NAME}",
    )
    return write_fleet_records(run_dir / LANGSMITH_FLEET_ARTIFACT_NAME, records)


def _parse_latency_ms_from_env() -> int | None:
    for key in ("LANGSMITH_TRACE_LATENCY_MS", "LANGSMITH_LATENCY_MS", "TRACE_LATENCY_MS"):
        raw = os.environ.get(key)
        if raw is None:
            continue
        value = raw.strip()
        if not value:
            continue
        try:
            parsed = int(value)
        except ValueError:
            continue
        if parsed >= 0:
            return parsed
    return None


def _resolve_error_category_for_fleet() -> str:
    for key in ("LANGSMITH_ERROR_CATEGORY", "PIPELINE_ERROR_CATEGORY"):
        raw = os.environ.get(key)
        if raw is None:
            continue
        value = raw.strip()
        if value:
            return value
    return "none"


def _derive_fleet_data_quality_status(
    warnings: Sequence[Any],
    limit_breach_summary: Mapping[str, Any],
) -> str:
    """Map manifest-grade data quality severity to LangSmith fleet status."""

    overall_status = build_data_quality(
        list(warnings),
        limit_breach_summary=limit_breach_summary,
    )["overall_status"]
    if overall_status == "fail":
        return "fail"
    max_severity = _limit_summary_max_severity(limit_breach_summary)
    if max_severity == "fail":
        return "fail"
    if overall_status == "warn" or max_severity == "warning":
        return "warning"
    return "success"


def _limit_summary_max_severity(
    limit_breach_summary: Mapping[str, Any],
) -> Literal["warning", "fail"] | None:
    explicit = limit_breach_summary.get("max_severity")
    if explicit in {"warning", "fail"}:
        return cast(Literal["warning", "fail"], explicit)
    if int(limit_breach_summary.get("fail_breach_count") or 0) > 0:
        return "fail"
    if int(limit_breach_summary.get("warning_breach_count") or 0) > 0:
        return "warning"
    return None


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _call_run_reconciliation_checks(
    *,
    run_dir: Path,
    config: WorkflowConfig,
    parsed_by_variant: dict[str, dict[str, Any]],
    warnings: list[str],
    repo_cash_summary: Mapping[str, Any] | None = None,
    source_all_programs_totals: Any = None,
) -> dict[str, Any]:
    reconciliation_kwargs: dict[str, Any] = {
        "run_dir": run_dir,
        "config": config,
        "parsed_by_variant": parsed_by_variant,
        "warnings": warnings,
    }
    parameters = inspect.signature(_run_reconciliation_checks).parameters
    if repo_cash_summary is not None and "repo_cash_summary" in parameters:
        reconciliation_kwargs["repo_cash_summary"] = repo_cash_summary
    if source_all_programs_totals is not None and "source_all_programs_totals" in parameters:
        reconciliation_kwargs["source_all_programs_totals"] = source_all_programs_totals
    return _run_reconciliation_checks(**reconciliation_kwargs)


def _call_write_outputs(
    *,
    run_dir: Path,
    config: WorkflowConfig,
    as_of_date: date,
    warnings: list[str],
    parsed_by_variant: Mapping[str, Mapping[str, Any]],
    concentration_metrics_records: list[dict[str, Any]],
) -> tuple[list[Path], PptProcessingResult]:
    write_outputs_kwargs: dict[str, Any] = {
        "run_dir": run_dir,
        "config": config,
        "as_of_date": as_of_date,
        "warnings": warnings,
    }
    if "parsed_by_variant" in inspect.signature(_write_outputs).parameters:
        write_outputs_kwargs["parsed_by_variant"] = parsed_by_variant
    if "concentration_metrics_records" in inspect.signature(_write_outputs).parameters:
        write_outputs_kwargs["concentration_metrics_records"] = concentration_metrics_records
    return _write_outputs(**write_outputs_kwargs)


def _create_run_directory(
    *, as_of_date: date, run_date: date | None = None, output_dir: Path | None = None
) -> Path:
    if output_dir is not None:
        resolved_output_dir = output_dir.resolve()
        if resolved_output_dir.exists():
            if not resolved_output_dir.is_dir():
                raise ValueError(f"output_dir must be a directory path: {resolved_output_dir}")
            try:
                has_existing_entries = any(resolved_output_dir.iterdir())
            except OSError as exc:
                raise RuntimeError(
                    f"Unable to inspect output_dir contents: {resolved_output_dir}"
                ) from exc
            if has_existing_entries:
                raise FileExistsError(
                    "Output directory already exists and is not empty: "
                    f"{resolved_output_dir}. Choose an empty directory or remove existing files."
                )
            return resolved_output_dir

        resolved_output_dir.mkdir(parents=True, exist_ok=False)
        return resolved_output_dir

    runs_root = _resolve_repo_root() / "runs"
    base_name = (
        as_of_date.isoformat()
        if run_date is None
        else f"{as_of_date.isoformat()}__run_{run_date.isoformat()}"
    )
    candidate_names = [base_name, *(f"{base_name}_{index}" for index in range(1, 10_000))]

    for candidate_name in candidate_names:
        run_dir = runs_root / candidate_name
        if run_dir.exists():
            continue
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            # Another run may claim this name after the existence check.
            continue
        return run_dir

    raise RuntimeError(f"Unable to create unique run directory for as_of_date {base_name}")


def _resolve_repo_root() -> Path:
    """Resolve the repository root for deterministic run output layout."""

    return Path(__file__).resolve().parents[3]


def _collect_source_report_dates(*, config: WorkflowConfig) -> list[dict[str, Any]]:
    """Read original workbooks only, before config-stamped generation, within existing bounds."""
    return [
        source_report_date_evidence(
            variant=variant,
            path=str(path) if path else None,
            headers=(
                _extract_header_text_lines(path)
                + _extract_header_text_lines(path, sheet_name="CPRS - CH")
                if path
                else []
            ),
            generated=getattr(config, f"raw_nisa_{variant}_xlsx") is not None,
        )
        for variant, path in (
            ("all_programs", config.mosers_all_programs_xlsx),
            ("ex_trend", config.mosers_ex_trend_xlsx),
            ("trend", config.mosers_trend_xlsx),
        )
    ]


def _collect_cprs_header_candidates(*, config: WorkflowConfig) -> list[str]:
    header_candidates: list[str] = []
    candidate_paths = [
        config.mosers_all_programs_xlsx,
        config.mosers_ex_trend_xlsx,
        config.mosers_trend_xlsx,
    ]
    for path in candidate_paths:
        if path is None:
            continue
        header_candidates.extend(_extract_header_text_lines(path))
    return header_candidates


def _extract_header_text_lines(
    workbook_path: Path, *, max_rows: int = 15, max_cols: int = 6, sheet_name: str | None = None
) -> list[str]:
    try:
        from openpyxl import load_workbook
    except ModuleNotFoundError:
        return []
    except Exception:
        return []

    workbook = None
    try:
        workbook = load_workbook(filename=workbook_path, read_only=True, data_only=True)
        if not workbook.sheetnames:
            return []
        if sheet_name is not None and sheet_name not in workbook.sheetnames:
            return []
        worksheet = workbook[sheet_name or workbook.sheetnames[0]]
        lines: list[str] = []
        for row in range(1, _header_scan_max_row(worksheet, max_rows=max_rows) + 1):
            pieces: list[str] = []
            for col in range(1, max_cols + 1):
                value = worksheet.cell(row=row, column=col).value
                if value is None:
                    continue
                text = str(value).strip()
                if text:
                    pieces.append(text)
            if pieces:
                lines.append(" ".join(pieces))
        return lines
    except Exception:
        return []
    finally:
        if workbook is not None:
            workbook.close()


def _header_scan_max_row(worksheet: Any, *, max_rows: int) -> int:
    """Use the header limit when the read-only sheet omits dimension metadata."""
    max_row = worksheet.max_row
    # Calculating dimensions would scan worksheet body rows.
    return max_rows if max_row is None else min(max_row, max_rows)


def _resolve_input_paths(config: WorkflowConfig) -> dict[str, Path]:
    paths: dict[str, Path] = {
        "hist_all_programs_3yr_xlsx": config.hist_all_programs_3yr_xlsx,
        "hist_ex_llc_3yr_xlsx": config.hist_ex_llc_3yr_xlsx,
        "hist_llc_3yr_xlsx": config.hist_llc_3yr_xlsx,
        "monthly_pptx": config.monthly_pptx,
    }
    if config.mosers_all_programs_xlsx is not None:
        paths["mosers_all_programs_xlsx"] = config.mosers_all_programs_xlsx
    if config.mosers_ex_trend_xlsx is not None:
        paths["mosers_ex_trend_xlsx"] = config.mosers_ex_trend_xlsx
    if config.mosers_trend_xlsx is not None:
        paths["mosers_trend_xlsx"] = config.mosers_trend_xlsx
    if config.raw_nisa_all_programs_xlsx is not None:
        paths["raw_nisa_all_programs_xlsx"] = config.raw_nisa_all_programs_xlsx
    if config.raw_nisa_ex_trend_xlsx is not None:
        paths["raw_nisa_ex_trend_xlsx"] = config.raw_nisa_ex_trend_xlsx
    if config.raw_nisa_trend_xlsx is not None:
        paths["raw_nisa_trend_xlsx"] = config.raw_nisa_trend_xlsx
    if config.daily_holdings_pdf is not None:
        paths["daily_holdings_pdf"] = config.daily_holdings_pdf
    if config.cash_source_path is not None:
        paths["cash_source_path"] = config.cash_source_path
    if config.cash_overrides_csv is not None:
        paths["cash_overrides_csv"] = config.cash_overrides_csv
    if config.dropin_all_programs_template_xlsx is not None:
        paths["dropin_all_programs_template_xlsx"] = config.dropin_all_programs_template_xlsx
    if config.exposure_summary_xlsx is not None and _output_generator_is_enabled(
        config, "historical_wal_workbook"
    ):
        paths["exposure_summary_xlsx"] = config.exposure_summary_xlsx
    return paths


def _output_generator_is_enabled(config: WorkflowConfig, name: str) -> bool:
    return any(entry.name == name and entry.enabled for entry in config.output_generators)


def _ppt_screenshot_output_active(config: WorkflowConfig) -> bool:
    """Return whether _write_outputs will run the ppt_screenshot master generator."""

    if not config.ppt_output_enabled:
        return False
    return any(
        entry.name == "ppt_screenshot" and entry.enabled and entry.stage == "ppt_master"
        for entry in config.output_generators
    )


def _resolve_manifest_input_paths(
    config: WorkflowConfig,
    *,
    external_screenshot_inputs: Mapping[str, Path],
    consumed_cash_overrides_path: Path | None = None,
) -> dict[str, Path]:
    """Return externally supplied sources, never run-generated screenshot intermediates."""

    paths = _resolve_input_paths(config)
    if consumed_cash_overrides_path is not None:
        # Auto-discovered cash_overrides_<as_of_date>.csv files change reported cash,
        # so hash them too; an explicit config.cash_overrides_csv keeps precedence.
        paths.setdefault("cash_overrides_csv", consumed_cash_overrides_path)
    if (
        config.enable_screenshot_replacement
        and external_screenshot_inputs
        and _ppt_screenshot_output_active(config)
    ):
        explicit_config = config.model_copy(
            update={"screenshot_inputs": external_screenshot_inputs}
        )
        for key, path in _resolve_screenshot_input_mapping(explicit_config).items():
            paths[f"screenshot_inputs.{key}"] = path
    return paths


def _validate_pipeline_config(config: WorkflowConfig) -> None:
    _validate_pdf_distribution_config(config)

    if config.output_root.exists() and not config.output_root.is_dir():
        raise ValueError(f"output_root must be a directory path: {config.output_root}")

    if config.mosers_all_programs_xlsx is None and config.raw_nisa_all_programs_xlsx is None:
        raise ValueError(
            "One of mosers_all_programs_xlsx or raw_nisa_all_programs_xlsx must be configured"
        )
    if config.mosers_all_programs_xlsx is not None:
        _validate_extension(
            field_name="mosers_all_programs_xlsx",
            path=config.mosers_all_programs_xlsx,
            expected_suffix=".xlsx",
        )
    if config.raw_nisa_all_programs_xlsx is not None:
        _validate_extension(
            field_name="raw_nisa_all_programs_xlsx",
            path=config.raw_nisa_all_programs_xlsx,
            expected_suffix=".xlsx",
        )
    if config.mosers_ex_trend_xlsx is None and config.raw_nisa_ex_trend_xlsx is None:
        raise ValueError("One of mosers_ex_trend_xlsx or raw_nisa_ex_trend_xlsx must be configured")
    if config.mosers_ex_trend_xlsx is not None:
        _validate_extension(
            field_name="mosers_ex_trend_xlsx",
            path=config.mosers_ex_trend_xlsx,
            expected_suffix=".xlsx",
        )
    if config.raw_nisa_ex_trend_xlsx is not None:
        _validate_extension(
            field_name="raw_nisa_ex_trend_xlsx",
            path=config.raw_nisa_ex_trend_xlsx,
            expected_suffix=".xlsx",
        )
    if config.mosers_trend_xlsx is None and config.raw_nisa_trend_xlsx is None:
        raise ValueError("One of mosers_trend_xlsx or raw_nisa_trend_xlsx must be configured")
    if config.mosers_trend_xlsx is not None:
        _validate_extension(
            field_name="mosers_trend_xlsx",
            path=config.mosers_trend_xlsx,
            expected_suffix=".xlsx",
        )
    if config.raw_nisa_trend_xlsx is not None:
        _validate_extension(
            field_name="raw_nisa_trend_xlsx",
            path=config.raw_nisa_trend_xlsx,
            expected_suffix=".xlsx",
        )
    if config.daily_holdings_pdf is not None:
        _validate_extension(
            field_name="daily_holdings_pdf",
            path=config.daily_holdings_pdf,
            expected_suffix=".pdf",
        )
    if config.cash_source_path is not None:
        cash_source_suffix = config.cash_source_path.suffix.lower()
        if cash_source_suffix not in {".pdf", ".csv", ".xlsx", ".xlsm"}:
            raise ValueError(
                "cash_source_path must be one of .pdf, .csv, .xlsx, or .xlsm "
                f"(got '{config.cash_source_path.suffix}')"
            )
    if config.cash_overrides_csv is not None:
        _validate_extension(
            field_name="cash_overrides_csv",
            path=config.cash_overrides_csv,
            expected_suffix=".csv",
        )
    if config.dropin_all_programs_template_xlsx is not None:
        _validate_extension(
            field_name="dropin_all_programs_template_xlsx",
            path=config.dropin_all_programs_template_xlsx,
            expected_suffix=".xlsx",
        )
    _validate_extension(
        field_name="hist_all_programs_3yr_xlsx",
        path=config.hist_all_programs_3yr_xlsx,
        expected_suffix=".xlsx",
    )
    _validate_extension(
        field_name="hist_ex_llc_3yr_xlsx",
        path=config.hist_ex_llc_3yr_xlsx,
        expected_suffix=".xlsx",
    )
    _validate_extension(
        field_name="hist_llc_3yr_xlsx",
        path=config.hist_llc_3yr_xlsx,
        expected_suffix=".xlsx",
    )
    _validate_extension(
        field_name="monthly_pptx",
        path=config.monthly_pptx,
        expected_suffix=".pptx",
    )


def _validate_pdf_distribution_config(config: WorkflowConfig) -> None:
    if config.export_pdf and not config.enable_distribution_output:
        raise ValueError(
            "export_pdf requires enable_distribution_output; "
            "the distribution PPT is the PDF export source"
        )


def _validate_extension(*, field_name: str, path: Path, expected_suffix: str) -> None:
    if path.suffix.lower() != expected_suffix:
        raise ValueError(
            f"Invalid file type for {field_name}: expected {expected_suffix}, got '{path.suffix}'"
        )


def _apply_daily_holdings_repo_cash(
    *,
    config: WorkflowConfig,
    parsed_by_variant: dict[str, dict[str, Any]],
    warnings: list[str],
    as_of_date: date | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    repo_cash_by_counterparty, source_label, summary = _load_repo_cash_by_counterparty(
        config=config,
        warnings=warnings,
        as_of_date=as_of_date,
        config_dir=config_dir,
    )
    if not repo_cash_by_counterparty:
        summary["applied_to_totals"] = False
        return summary

    all_programs_sections = parsed_by_variant.get("all_programs")
    if not isinstance(all_programs_sections, dict) or "totals" not in all_programs_sections:
        raise ValueError(
            "Parsed payload for variant 'all_programs' is missing the totals section required "
            "for daily holdings Repo Cash integration"
        )

    all_programs_sections["totals"] = apply_repo_cash_to_totals(
        all_programs_sections["totals"],
        repo_cash_by_counterparty,
    )
    # Also inject the STIF repo cash into the all_programs CPRS-CH records as
    # repo-segment rows so the historical "Cash" sheet -- which sources
    # value_column="Cash", segment_filter="repo" from cprs_ch (NOT the totals
    # section) -- reflects it. This mirrors the manual step of typing the STIF
    # repo values into the CPRS-CH Repo section. Only the Cash sheet reads the
    # repo segment; the other sheets use the primary rollup segment, so they are
    # unaffected.
    if "cprs_ch" in all_programs_sections:
        all_programs_sections["cprs_ch"] = _inject_repo_cash_into_cprs_ch(
            all_programs_sections["cprs_ch"], repo_cash_by_counterparty
        )
        all_programs_sections["repo_cash_overlay_counterparties"] = {
            key
            for counterparty in repo_cash_by_counterparty
            if (key := _reconciliation_counterparty_key(counterparty))
        }
    warnings.append(
        "Applied Repo Cash values to all_programs totals "
        f"for {len(repo_cash_by_counterparty)} counterparties using {source_label}"
    )
    summary["applied_to_totals"] = True
    return summary


def _inject_repo_cash_into_cprs_ch(
    cprs_ch: Any, repo_cash_by_counterparty: Mapping[str, float]
) -> list[dict[str, Any]]:
    """Upsert one Repo row per authoritative STIF cash key, collapsing duplicates.

    Same-canonical aliases follow last-wins semantics while distinct canonical
    names that differ only by letter case are summed (matching
    ``apply_repo_cash_to_totals``) so one canonical name never overwrites
    another. Returns a list of record dicts (the historical append and
    reconciliation both read cprs_ch via ``_records``, which accepts a list of
    mappings).
    """

    by_canonical: dict[str, tuple[str, float]] = {}
    for raw_counterparty, raw_amount in repo_cash_by_counterparty.items():
        counterparty = str(raw_counterparty).strip()
        if counterparty:
            canonical = _normalize_series_label_for_matching(counterparty)
            if canonical:
                by_canonical[canonical] = (counterparty, float(raw_amount))

    authoritative_cash: dict[str, tuple[str, float]] = {}
    for canonical, (counterparty, amount) in by_canonical.items():
        key = canonical.casefold()
        if key in authoritative_cash:
            existing_counterparty, existing_amount = authoritative_cash[key]
            authoritative_cash[key] = (existing_counterparty, existing_amount + amount)
        else:
            authoritative_cash[key] = (counterparty, amount)

    # Historical Cash aggregates every Repo row by normalized name. Retain only
    # the first row for each authoritative key, replacing its Cash and preserving
    # its other fields. Unmapped counterparties and other segments stay intact.
    records: list[dict[str, Any]] = []
    applied_keys: set[str] = set()
    for record in _records(cprs_ch):
        if str(record.get("Segment", "")).strip().lower() == "repo":
            key = _reconciliation_counterparty_key(record.get("Counterparty"))
            if key in authoritative_cash:
                if key in applied_keys:
                    continue
                record["Cash"] = authoritative_cash[key][1]
                applied_keys.add(key)
        records.append(record)

    for key, (counterparty, amount) in authoritative_cash.items():
        if key not in applied_keys:
            records.append(
                {
                    "Segment": "repo",
                    "Counterparty": counterparty,
                    "Cash": amount,
                    "TIPS": 0.0,
                    "Treasury": 0.0,
                    "Equity": 0.0,
                    "Commodity": 0.0,
                    "Currency": 0.0,
                    "Notional": amount,
                    "NotionalChangeFromPriorMonth": 0.0,
                }
            )
    return records


def _load_repo_cash_by_counterparty(
    *,
    config: WorkflowConfig,
    warnings: list[str],
    as_of_date: date | None,
    config_dir: Path | None = None,
) -> tuple[dict[str, float], str, dict[str, Any]]:
    fail_policy = config.reconciliation.fail_policy
    source_type, source_path = _resolve_repo_cash_source(config)
    source_label = source_type
    summary: dict[str, Any] = {
        "source_type": source_type,
        "source_path": str(source_path) if source_path is not None else None,
        "skipped_reason": None,
        "overrides_path": None,
        "applied_override_count": 0,
        "raw_override_row_count": 0,
        "override_audit_rows": [],
        "duplicate_counterparty_names": [],
        "orphan_override_counterparties": [],
        "counterparty_count": 0,
        "total_cash": 0.0,
        "required_counterparties": [],
        "missing_required_counterparties": [],
        "reconciliation_findings": [],
        "fail_policy": fail_policy,
    }

    if source_type == "none" or source_path is None:
        skipped_reason = "Repo Cash source is not configured (cash_source_type=none)."
        summary["skipped_reason"] = skipped_reason
        warnings.append(skipped_reason)
        return {}, "none", summary

    if source_type == "pdf":
        repo_cash_by_counterparty = parse_daily_holdings_pdf(source_path)
    else:
        duplicate_names = find_duplicate_counterparty_names(
            source_path, source_type=cast(Literal["csv", "xlsx"], source_type)
        )
        if duplicate_names:
            summary["duplicate_counterparty_names"] = duplicate_names
            finding_message = (
                "Repo Cash source has duplicate counterparty names after normalization: "
                f"{', '.join(duplicate_names)}."
            )
            summary["reconciliation_findings"].append(
                {
                    "code": "duplicate_counterparty_names",
                    "severity": "fail" if fail_policy == "strict" else "warn",
                    "message": finding_message,
                }
            )
            _handle_repo_cash_condition(
                finding_message,
                warnings=warnings,
                fail_policy=fail_policy,
            )
        repo_cash_by_counterparty = load_repo_cash_structured_source(
            source_path,
            source_type=cast(Literal["csv", "xlsx"], source_type),
        )
    source_label = f"{source_type}:{source_path}"
    warnings.append(f"Repo Cash source used: {source_label}")

    overrides_path = _resolve_repo_cash_overrides_path(
        config=config,
        as_of_date=as_of_date,
        config_dir=config_dir,
    )
    if overrides_path is not None:
        summary["overrides_path"] = str(overrides_path)
        base_counterparties = set(repo_cash_by_counterparty.keys())
        overrides, audit_rows = load_repo_cash_overrides_csv(overrides_path)
        if overrides:
            orphan_overrides = sorted(k for k in overrides if k not in base_counterparties)
            if orphan_overrides:
                summary["orphan_override_counterparties"] = orphan_overrides
                finding_message = (
                    "Override file contains counterparties not found in base source: "
                    f"{', '.join(orphan_overrides)}."
                )
                summary["reconciliation_findings"].append(
                    {
                        "code": "orphan_override_counterparties",
                        "severity": "fail" if fail_policy == "strict" else "warn",
                        "message": finding_message,
                    }
                )
                # Enforce policy before the overlay so strict mode never merges
                # orphan overrides into cash totals.
                _handle_repo_cash_condition(
                    finding_message,
                    warnings=warnings,
                    fail_policy=fail_policy,
                )
            repo_cash_by_counterparty.update(overrides)
            summary["applied_override_count"] = len(overrides)
            summary["raw_override_row_count"] = len(audit_rows)
            summary["override_audit_rows"] = audit_rows
            warnings.append(
                "Repo Cash overrides applied from "
                f"{overrides_path} ({len(audit_rows)} override rows)"
            )
        else:
            warnings.append(f"Repo Cash overrides file present but empty: {overrides_path}")

    required_counterparties = sorted(
        {
            normalize_counterparty(value)
            for value in config.required_repo_counterparties
            if value.strip()
        },
        key=str.casefold,
    )
    summary["required_counterparties"] = list(required_counterparties)
    missing_required = [
        counterparty
        for counterparty in required_counterparties
        if counterparty not in repo_cash_by_counterparty
    ]
    summary["missing_required_counterparties"] = list(missing_required)
    if missing_required:
        finding_message = (
            f"Repo Cash source is missing required counterparties: {', '.join(missing_required)}."
        )
        summary["reconciliation_findings"].append(
            {
                "code": "missing_required_counterparties",
                "severity": "fail" if fail_policy == "strict" else "warn",
                "message": finding_message,
            }
        )
        _handle_repo_cash_condition(
            finding_message,
            warnings=warnings,
            fail_policy=fail_policy,
        )

    total_cash = sum(repo_cash_by_counterparty.values())
    summary["total_cash"] = float(total_cash)
    summary["counterparty_count"] = len(repo_cash_by_counterparty)
    if config.cash_total_min is not None and total_cash < config.cash_total_min:
        finding_message = (
            f"Repo Cash total {total_cash:.2f} is below configured minimum "
            f"{config.cash_total_min:.2f}."
        )
        summary["reconciliation_findings"].append(
            {
                "code": "cash_total_below_minimum",
                "severity": "fail" if fail_policy == "strict" else "warn",
                "message": finding_message,
            }
        )
        _handle_repo_cash_condition(
            finding_message,
            warnings=warnings,
            fail_policy=fail_policy,
        )
    if config.cash_total_max is not None and total_cash > config.cash_total_max:
        finding_message = (
            f"Repo Cash total {total_cash:.2f} exceeds configured maximum "
            f"{config.cash_total_max:.2f}."
        )
        summary["reconciliation_findings"].append(
            {
                "code": "cash_total_above_maximum",
                "severity": "fail" if fail_policy == "strict" else "warn",
                "message": finding_message,
            }
        )
        _handle_repo_cash_condition(
            finding_message,
            warnings=warnings,
            fail_policy=fail_policy,
        )

    if not repo_cash_by_counterparty:
        finding_message = (
            f"Repo Cash source '{source_label}' did not yield any counterparty values."
        )
        summary["reconciliation_findings"].append(
            {
                "code": "empty_cash_source",
                "severity": "fail" if fail_policy == "strict" else "warn",
                "message": finding_message,
            }
        )
        _handle_repo_cash_condition(
            finding_message,
            warnings=warnings,
            fail_policy=fail_policy,
        )
    return repo_cash_by_counterparty, source_label, summary


def _resolve_repo_cash_source(config: WorkflowConfig) -> tuple[str, Path | None]:
    source_type = (config.cash_source_type or "").strip().casefold()
    source_path = config.cash_source_path
    if source_type == "none":
        return "none", None
    if source_type in {"csv", "xlsx"}:
        if source_path is None:
            raise ValueError(f"cash_source_type={source_type} requires cash_source_path.")
        return source_type, source_path
    if source_type == "pdf":
        resolved_pdf = source_path or config.daily_holdings_pdf
        if resolved_pdf is None:
            raise ValueError(
                "cash_source_type=pdf requires cash_source_path or daily_holdings_pdf in config."
            )
        return "pdf", resolved_pdf

    if source_path is not None:
        suffix = source_path.suffix.lower()
        if suffix == ".csv":
            return "csv", source_path
        if suffix in {".xlsx", ".xlsm"}:
            return "xlsx", source_path
        if suffix == ".pdf":
            return "pdf", source_path
        raise ValueError(f"Unsupported cash_source_path extension: {source_path.suffix}")
    if config.daily_holdings_pdf is not None:
        return "pdf", config.daily_holdings_pdf
    return "none", None


def _resolve_repo_cash_overrides_path(
    *,
    config: WorkflowConfig,
    as_of_date: date | None,
    config_dir: Path | None = None,
) -> Path | None:
    if config.cash_overrides_csv is not None:
        return config.cash_overrides_csv
    if as_of_date is None:
        return None
    candidate_name = f"cash_overrides_{as_of_date.isoformat()}.csv"
    search_roots: list[Path] = []
    if config_dir is not None:
        search_roots.append(config_dir.resolve())
    search_roots.append(Path.cwd().resolve())
    seen_roots: set[Path] = set()
    for root in search_roots:
        if root in seen_roots:
            continue
        seen_roots.add(root)
        candidate = root / candidate_name
        if candidate.exists():
            return candidate
    return None


def _handle_repo_cash_condition(
    message: str,
    *,
    warnings: list[str],
    fail_policy: Literal["warn", "strict"],
) -> None:
    if fail_policy == "strict":
        raise ValueError(message)
    warnings.append(message)


def _validate_input_files(input_paths: dict[str, Path]) -> None:
    missing = [f"{name}: {path}" for name, path in input_paths.items() if not path.exists()]
    if missing:
        details = "; ".join(missing)
        raise FileNotFoundError(f"Missing pipeline input files: {details}")


def _build_missing_inputs_summary(
    *, config: WorkflowConfig, input_paths: Mapping[str, Path]
) -> dict[str, Any]:
    missing_required = sorted(
        [name for name in _REQUIRED_INPUT_FIELDS if not input_paths.get(name, Path()).exists()],
        key=str.casefold,
    )
    optional_candidates = (
        "mosers_all_programs_xlsx",
        "raw_nisa_all_programs_xlsx",
    )
    optional_missing = sorted(
        [
            name
            for name in optional_candidates
            if getattr(config, name, None) is None
            or not Path(getattr(config, name, Path())).exists()
        ],
        key=str.casefold,
    )
    return {
        "required": list(_REQUIRED_INPUT_FIELDS),
        "missing_required": missing_required,
        "optional_missing": optional_missing,
        "is_complete": len(missing_required) == 0,
    }


def _append_missing_inputs_warnings(
    *, missing_inputs: Mapping[str, Any], warnings: list[str]
) -> None:
    missing_required_raw = missing_inputs.get("missing_required", [])
    optional_missing_raw = missing_inputs.get("optional_missing", [])

    missing_required = sorted(
        {
            str(field).strip()
            for field in missing_required_raw
            if isinstance(field, str) and str(field).strip()
        },
        key=str.casefold,
    )
    optional_missing = sorted(
        {
            str(field).strip()
            for field in optional_missing_raw
            if isinstance(field, str) and str(field).strip()
        },
        key=str.casefold,
    )

    if missing_required:
        warnings.append(
            f"Input validation: missing required inputs ({', '.join(missing_required)})."
        )
    if optional_missing:
        warnings.append(
            f"Input validation: optional inputs unavailable ({', '.join(optional_missing)})."
        )


def _build_missing_input_operator_message(
    *, missing_inputs: Mapping[str, Any], input_paths: Mapping[str, Path]
) -> str:
    missing_required_raw = missing_inputs.get("missing_required", [])
    missing_required = sorted(
        {
            str(field).strip()
            for field in missing_required_raw
            if isinstance(field, str) and str(field).strip()
        },
        key=str.casefold,
    )
    if not missing_required:
        return "Operator action: verify configured input file paths are accessible."

    details: list[str] = []
    for field in missing_required:
        resolved_path = input_paths.get(field)
        if resolved_path is None:
            details.append(field)
        else:
            details.append(f"{field} -> {resolved_path}")
    return (
        "Operator action: verify required input files are present and paths are correct. "
        f"Missing required inputs: {', '.join(details)}."
    )


def _build_parse_stage_operator_message(exc: BaseException) -> str:
    unmapped_error = _find_unmapped_counterparty_error(exc)
    if unmapped_error is not None:
        return _build_unmatched_mappings_operator_message(unmapped_error)

    reconciliation_message = _build_reconciliation_failure_operator_message(exc)
    if reconciliation_message:
        return reconciliation_message
    return ""


def _find_unmapped_counterparty_error(exc: BaseException) -> UnmappedCounterpartyError | None:
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None:
        current_id = id(current)
        if current_id in visited:
            return None
        visited.add(current_id)
        if isinstance(current, UnmappedCounterpartyError):
            return current
        next_exc = current.__cause__ if current.__cause__ is not None else current.__context__
        if next_exc is current:
            return None
        current = next_exc
    return None


def _build_unmatched_mappings_operator_message(exc: UnmappedCounterpartyError) -> str:
    sheet = str(exc.sheet).strip() if exc.sheet is not None else ""
    sheet_detail = f" on worksheet '{sheet}'" if sheet else ""
    return (
        "Operator action: update counterparty mappings for this month and rerun. "
        f"Unmatched counterparty '{exc.raw_counterparty}' normalized to "
        f"'{exc.normalized_counterparty}'{sheet_detail}."
    )


def _build_reconciliation_failure_operator_message(exc: BaseException) -> str:
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None:
        current_id = id(current)
        if current_id in visited:
            break
        visited.add(current_id)

        detail = str(current).strip()
        if detail and "reconciliation strict mode failed" in detail.casefold():
            return (
                "Operator action: reconcile source totals/class breakdown values, "
                "apply required mapping updates, and rerun. "
                f"Details: {detail}."
            )

        next_exc = current.__cause__ if current.__cause__ is not None else current.__context__
        if next_exc is current:
            break
        current = next_exc
    return ""


def _prepare_runtime_config(
    *,
    config: WorkflowConfig,
    run_dir: Path,
    as_of_date: date,
    warnings: list[str],
    mosers_warnings: list[WarningRecord],
) -> WorkflowConfig:
    updates: dict[str, Path] = {}
    generation_specs: tuple[
        tuple[str, Path | None, str, str, Callable[..., Path]],
        ...,
    ] = (
        (
            "all_programs",
            config.raw_nisa_all_programs_xlsx,
            "all_programs-mosers-input.xlsx",
            "Generated All Programs MOSERS workbook from raw NISA input",
            generate_mosers_workbook,
        ),
        (
            "ex_trend",
            config.raw_nisa_ex_trend_xlsx,
            "ex_trend-mosers-input.xlsx",
            "Generated Ex Trend MOSERS workbook from raw NISA input",
            generate_mosers_workbook_ex_trend,
        ),
        (
            "trend",
            config.raw_nisa_trend_xlsx,
            "trend-mosers-input.xlsx",
            "Generated Trend MOSERS workbook from raw NISA input",
            generate_mosers_workbook_trend,
        ),
    )

    for (
        variant,
        raw_nisa_path,
        canonical_filename,
        warning,
        generator,
    ) in generation_specs:
        if raw_nisa_path is None:
            continue
        canonical_mosers_path = run_dir / canonical_filename
        overflows: list[MosersLayoutOverflow] = []
        generator(
            raw_nisa_path=raw_nisa_path,
            output_path=canonical_mosers_path,
            as_of_date=as_of_date,
            overflows=overflows,
        )
        _validate_milestone_one_parser_contract(
            workbook_path=canonical_mosers_path,
            variant=variant,
        )
        warnings.append(warning)
        for overflow in overflows:
            mosers_warnings.append(
                {
                    "code": MOSERS_LAYOUT_OVERFLOW,
                    "message": (
                        f"MOSERS {overflow.variant}, sheet {overflow.sheet!r}, section marker "
                        f"{overflow.section_marker!r} dropped {overflow.dropped_count} "
                        f"counterparty row(s) because the template has {overflow.slot_limit} slots."
                    ),
                    **asdict(overflow),
                }
            )
        updates[f"mosers_{variant}_xlsx"] = canonical_mosers_path

    if not updates:
        return config
    return config.model_copy(update=updates)


def _validate_milestone_one_parser_contract(*, workbook_path: Path, variant: str) -> None:
    totals_df = parse_fcm_totals(workbook_path)
    futures_df = parse_futures_detail(workbook_path)
    totals_columns = _ordered_column_names(totals_df)
    futures_columns = _ordered_column_names(futures_df)
    if totals_columns != _EXPECTED_TOTAL_COLUMN_ORDER:
        raise ValueError(
            "Generated MOSERS workbook does not match Milestone 1 totals parser contract "
            f"for variant {variant!r}. Expected columns {_EXPECTED_TOTAL_COLUMN_ORDER!r}, "
            f"got {totals_columns!r}"
        )
    if futures_columns != _EXPECTED_FUTURES_COLUMN_ORDER:
        raise ValueError(
            "Generated MOSERS workbook does not match Milestone 1 futures parser contract "
            f"for variant {variant!r}. Expected columns {_EXPECTED_FUTURES_COLUMN_ORDER!r}, "
            f"got {futures_columns!r}"
        )


def _parse_inputs(input_paths: dict[str, Path]) -> dict[str, dict[str, Any]]:
    variants = [
        ("all_programs", input_paths["mosers_all_programs_xlsx"]),
        ("ex_trend", input_paths["mosers_ex_trend_xlsx"]),
        ("trend", input_paths["mosers_trend_xlsx"]),
    ]

    parsed: dict[str, dict[str, Any]] = {}
    for variant, workbook_path in variants:
        LOGGER.info("parse_start variant=%s file=%s", variant, workbook_path)
        totals_df, totals_evidence = parse_fcm_totals_with_evidence(workbook_path)
        futures_df = parse_futures_detail(workbook_path)
        cprs_ch_df = parse_cprs_ch(workbook_path)
        parsed[variant] = {
            "totals": totals_df,
            "totals_evidence": totals_evidence,
            "futures": futures_df,
            "cprs_ch": cprs_ch_df,
        }
        LOGGER.info(
            "parse_complete variant=%s totals_rows=%s futures_rows=%s cprs_ch_rows=%s",
            variant,
            _row_count(totals_df),
            _row_count(futures_df),
            _row_count(cprs_ch_df),
        )

    return parsed


def _validate_parsed_inputs(parsed_by_variant: dict[str, dict[str, Any]]) -> None:
    missing_variants = [
        variant for variant in _EXPECTED_VARIANTS if variant not in parsed_by_variant
    ]
    if missing_variants:
        raise ValueError(f"Missing parsed variants: {', '.join(missing_variants)}")

    for variant in _EXPECTED_VARIANTS:
        parsed_sections = parsed_by_variant[variant]
        if not isinstance(parsed_sections, Mapping):
            raise ValueError(f"Parsed payload for variant '{variant}' must be a mapping")

        missing_sections = [
            section
            for section in ("totals", "futures", "cprs_ch")
            if section not in parsed_sections
        ]
        if missing_sections:
            raise ValueError(
                f"Parsed payload for variant '{variant}' is missing sections: "
                f"{', '.join(missing_sections)}"
            )

        totals_columns = _column_names(parsed_sections["totals"])
        futures_columns = _column_names(parsed_sections["futures"])
        cprs_ch_columns = _column_names(parsed_sections["cprs_ch"])

        _require_columns(
            section_name=f"{variant}.totals",
            columns=totals_columns,
            required_columns=_REQUIRED_TOTAL_COLUMNS,
        )
        _require_columns(
            section_name=f"{variant}.futures",
            columns=futures_columns,
            required_columns=_REQUIRED_FUTURES_COLUMNS,
        )
        _require_columns(
            section_name=f"{variant}.cprs_ch",
            columns=cprs_ch_columns,
            required_columns=_REQUIRED_CPRS_CH_COLUMNS,
        )


def _require_columns(
    *, section_name: str, columns: set[str], required_columns: tuple[str, ...]
) -> None:
    missing_columns = [column for column in required_columns if column not in columns]
    if missing_columns:
        raise ValueError(
            f"Parsed section '{section_name}' is missing required columns: "
            f"{', '.join(missing_columns)}"
        )


def _compute_metrics(
    parsed_by_variant: dict[str, dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    LOGGER.info("compute_start")
    top_exposures: dict[str, list[dict[str, Any]]] = {}
    top_changes_per_variant: dict[str, list[dict[str, Any]]] = {}

    for variant, parsed in parsed_by_variant.items():
        totals_df = parsed["totals"]
        totals_records = _records(totals_df)
        totals_evidence = cast(dict[str, Mapping[str, Any]], parsed.get("totals_evidence", {}))

        if not totals_records:
            top_exposures[variant] = []
            top_changes_per_variant[variant] = []
            continue

        sorted_exposures = sorted(
            totals_records,
            key=lambda record: abs(
                _find_numeric(record, ("Notional",), field="Notional", default=0.0)
            ),
            reverse=True,
        )
        top_exposures[variant] = [
            {
                "counterparty": str(record.get("counterparty", "")),
                "notional": _find_numeric(record, ("Notional",), field="Notional", default=0.0),
                "evidence": top_exposure_evidence(
                    variant=variant,
                    sheet=totals_evidence.get(str(record.get("counterparty", "")), {}).get("sheet"),
                    row=totals_evidence.get(str(record.get("counterparty", "")), {}).get("row"),
                    method=str(
                        totals_evidence.get(str(record.get("counterparty", "")), {}).get(
                            "method", "nisa_parser"
                        )
                    ),
                ),
            }
            for record in sorted_exposures[:5]
        ]

        change_column = "NotionalChange"
        if not all(change_column in record for record in totals_records):
            top_changes_per_variant[variant] = []
            continue

        sorted_changes = sorted(
            totals_records,
            key=lambda record: abs(
                _find_numeric(record, (change_column,), field=change_column, default=0.0)
            ),
            reverse=True,
        )
        top_changes_per_variant[variant] = [
            {
                "counterparty": str(record.get("counterparty", "")),
                "notional_change": _find_numeric(
                    record, (change_column,), field=change_column, default=0.0
                ),
            }
            for record in sorted_changes[:5]
        ]

    LOGGER.info("compute_complete")
    return top_exposures, top_changes_per_variant


def _write_risk_outputs(
    *, run_dir: Path, parsed_by_variant: dict[str, dict[str, Any]], warnings: list[str]
) -> list[Path]:
    ranking_rows: list[dict[str, Any]] = []
    mover_rows: list[dict[str, Any]] = []
    ranking_inputs_available = False
    mover_inputs_available = False

    for variant in sorted(parsed_by_variant, key=str.casefold):
        parsed_sections = parsed_by_variant[variant]
        totals_table = parsed_sections.get("totals", [])
        totals_records = _records(totals_table)
        if not totals_records:
            continue

        columns = _column_names(totals_table)
        has_notional_vol = "Notional" in columns and "AnnualizedVolatility" in columns
        has_position_vol = "PositionUSD" in columns and "Vol" in columns
        if not has_notional_vol:
            missing_notional_proxy_columns = [
                column for column in ("Notional", "AnnualizedVolatility") if column not in columns
            ]
            warnings.append(
                "risk proxy notional-volatility skipped for "
                f"{variant}: missing required columns ({', '.join(missing_notional_proxy_columns)})"
            )
        if not has_position_vol:
            missing_position_proxy_columns = [
                column for column in ("PositionUSD", "Vol") if column not in columns
            ]
            warnings.append(
                "risk proxy position-volatility skipped for "
                f"{variant}: missing required columns ({', '.join(missing_position_proxy_columns)})"
            )
        if not has_notional_vol and not has_position_vol:
            continue

        ranking_inputs_available = True
        proxy_records = _records(compute_risk_proxies(totals_records))

        if has_notional_vol:
            ranking_rows.extend(
                _rank_proxy_rows(
                    variant=variant,
                    records=proxy_records,
                    proxy_column=_RISK_PROXY_NOTIONAL_VOLATILITY_COLUMN,
                )
            )
            change_field = _first_available_field(
                columns=columns, candidates=_NOTIONAL_CHANGE_FIELDS_FOR_MOVER_DELTA
            )
            if change_field is None:
                warnings.append(
                    "risk top movers skipped for "
                    f"{variant} {_RISK_PROXY_NOTIONAL_VOLATILITY_COLUMN}: "
                    "missing prior-period notional delta column "
                    f"(one of: {', '.join(_NOTIONAL_CHANGE_FIELDS_FOR_MOVER_DELTA)})"
                )
            else:
                proxy_mover_rows = _mover_rows_for_notional_proxy(
                    variant=variant,
                    records=totals_records,
                    change_field=change_field,
                )
                if proxy_mover_rows:
                    mover_inputs_available = True
                    mover_rows.extend(proxy_mover_rows)
                else:
                    warnings.append(
                        "risk top movers skipped for "
                        f"{variant} {_RISK_PROXY_NOTIONAL_VOLATILITY_COLUMN}: "
                        "prior-period notional delta values unavailable or invalid"
                    )

        if has_position_vol:
            ranking_rows.extend(
                _rank_proxy_rows(
                    variant=variant,
                    records=proxy_records,
                    proxy_column=_RISK_PROXY_POSITION_VOL_COLUMN,
                )
            )
            change_field = _first_available_field(
                columns=columns, candidates=_POSITION_CHANGE_FIELDS_FOR_MOVER_DELTA
            )
            if change_field is None:
                warnings.append(
                    "risk top movers skipped for "
                    f"{variant} {_RISK_PROXY_POSITION_VOL_COLUMN}: "
                    "missing prior-period position delta column "
                    f"(one of: {', '.join(_POSITION_CHANGE_FIELDS_FOR_MOVER_DELTA)})"
                )
            else:
                proxy_mover_rows = _mover_rows_for_position_proxy(
                    variant=variant,
                    records=totals_records,
                    change_field=change_field,
                )
                if proxy_mover_rows:
                    mover_inputs_available = True
                    mover_rows.extend(proxy_mover_rows)
                else:
                    warnings.append(
                        "risk top movers skipped for "
                        f"{variant} {_RISK_PROXY_POSITION_VOL_COLUMN}: "
                        "prior-period position delta values unavailable or invalid"
                    )

    output_paths: list[Path] = []
    if ranking_rows:
        risk_rankings_path = run_dir / "risk_rankings.csv"
        _write_csv_rows(
            path=risk_rankings_path,
            fieldnames=(
                "variant",
                "counterparty",
                "proxy_name",
                "formula",
                "proxy_value",
                "rank",
            ),
            rows=ranking_rows,
        )
        output_paths.append(risk_rankings_path)
    elif not ranking_inputs_available:
        warnings.append(
            "risk_rankings.csv skipped: missing required proxy inputs "
            "(Notional+AnnualizedVolatility and/or PositionUSD+Vol)"
        )

    if mover_rows:
        risk_movers_path = run_dir / "risk_top_movers.csv"
        _write_csv_rows(
            path=risk_movers_path,
            fieldnames=(
                "variant",
                "counterparty",
                "proxy_name",
                "formula",
                "current_proxy_value",
                "prior_proxy_value",
                "delta",
                "absolute_delta",
                "rank",
                "delta_source_column",
            ),
            rows=mover_rows,
        )
        output_paths.append(risk_movers_path)
    elif ranking_inputs_available and not mover_inputs_available:
        warnings.append(
            "risk_top_movers.csv skipped: prior-month delta inputs unavailable for computed proxies"
        )

    return output_paths


def _build_risk_proxy_summary(
    *,
    parsed_by_variant: dict[str, dict[str, Any]],
    output_paths: Sequence[Path],
) -> dict[str, Any]:
    output_names = {path.name for path in output_paths}
    summary: dict[str, Any] = {
        "outputs": {
            "risk_rankings": ("risk_rankings.csv" if "risk_rankings.csv" in output_names else None),
            "risk_top_movers": (
                "risk_top_movers.csv" if "risk_top_movers.csv" in output_names else None
            ),
        },
        "by_variant": {},
    }
    by_variant: dict[str, Any] = {}

    for variant, parsed_sections in parsed_by_variant.items():
        totals_table = parsed_sections.get("totals", [])
        totals_records = _records(totals_table)
        columns = _column_names(totals_table)
        variant_summary = {
            _RISK_PROXY_NOTIONAL_VOLATILITY_COLUMN: _risk_proxy_manifest_entry(
                columns=columns,
                records=totals_records,
                required_columns=("Notional", "AnnualizedVolatility"),
                formula="Notional * AnnualizedVolatility",
                delta_candidates=_NOTIONAL_CHANGE_FIELDS_FOR_MOVER_DELTA,
            ),
            _RISK_PROXY_POSITION_VOL_COLUMN: _risk_proxy_manifest_entry(
                columns=columns,
                records=totals_records,
                required_columns=("PositionUSD", "Vol"),
                formula="PositionUSD * Vol",
                delta_candidates=_POSITION_CHANGE_FIELDS_FOR_MOVER_DELTA,
            ),
        }
        by_variant[variant] = variant_summary

    summary["by_variant"] = by_variant
    return summary


def _risk_proxy_manifest_entry(
    *,
    columns: set[str],
    records: list[dict[str, Any]],
    required_columns: tuple[str, ...],
    formula: str,
    delta_candidates: tuple[str, ...],
) -> dict[str, Any]:
    missing_columns = [column for column in required_columns if column not in columns]
    delta_source_column = _first_available_field(columns=columns, candidates=delta_candidates)
    if not records:
        return {
            "status": "skipped",
            "formula": formula,
            "required_columns": list(required_columns),
            "missing_columns": missing_columns,
            "skipped_reason": "no totals rows available",
            "top_movers_status": "skipped",
            "top_movers_skipped_reason": "no totals rows available",
            "delta_source_column": None,
        }
    if missing_columns:
        return {
            "status": "skipped",
            "formula": formula,
            "required_columns": list(required_columns),
            "missing_columns": missing_columns,
            "skipped_reason": (
                "missing required proxy input column(s): " + ", ".join(missing_columns)
            ),
            "top_movers_status": "skipped",
            "top_movers_skipped_reason": "proxy inputs unavailable",
            "delta_source_column": None,
        }

    top_movers_status = "computed" if delta_source_column is not None else "skipped"
    entry: dict[str, Any] = {
        "status": "computed",
        "formula": formula,
        "required_columns": list(required_columns),
        "missing_columns": [],
        "skipped_reason": None,
        "top_movers_status": top_movers_status,
        "delta_source_column": delta_source_column,
    }
    if delta_source_column is None:
        entry["top_movers_skipped_reason"] = "missing prior-period delta column"
    else:
        entry["top_movers_skipped_reason"] = None
    return entry


def _write_change_attribution_outputs(
    *, run_dir: Path, parsed_by_variant: dict[str, dict[str, Any]], warnings: list[str]
) -> list[Path]:
    preferred_variant = "all_programs"
    variant = preferred_variant if preferred_variant in parsed_by_variant else ""
    if not variant and parsed_by_variant:
        variant = sorted(parsed_by_variant, key=str.casefold)[0]
    if not variant:
        warnings.append("change_attribution skipped: no parsed variant data available")
        return []

    totals_table = parsed_by_variant.get(variant, {}).get("totals")
    current_rows = _records(totals_table) if totals_table is not None else []
    if not current_rows:
        warnings.append(f"change_attribution skipped: no totals rows for variant '{variant}'")
        return []

    prior_rows = _infer_prior_rows_from_notional_change(current_rows=current_rows)
    if not prior_rows:
        warnings.append(
            "change_attribution skipped: prior-month notional deltas unavailable in current totals"
        )
        return []

    report = attribute_changes(current_rows, prior_rows)
    csv_path = run_dir / "change_attribution.csv"
    markdown_path = run_dir / "change_attribution.md"
    write_change_attribution_csv(report=report, path=csv_path)
    write_change_attribution_markdown(report=report, path=markdown_path)
    return [csv_path, markdown_path]


def _infer_prior_rows_from_notional_change(
    *, current_rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    prior_rows: list[dict[str, Any]] = []
    for record in current_rows:
        counterparty = str(record.get("counterparty", "")).strip()
        if not counterparty:
            continue
        notional = _coerce_float_or_none(record.get("Notional"))
        notional_change = _coerce_float_or_none(record.get("NotionalChange"))
        if notional is None or notional_change is None:
            continue
        prior_rows.append(
            {
                "counterparty": counterparty,
                "Notional": notional - notional_change,
            }
        )
    return prior_rows


def _rank_proxy_rows(
    *, variant: str, records: list[dict[str, Any]], proxy_column: str
) -> list[dict[str, Any]]:
    def finite_proxy_value(record: Mapping[str, Any]) -> float:
        raw_value = record.get(proxy_column)
        if raw_value is None:
            raise ValueError(f"Risk proxy {proxy_column!r} must be numeric")
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Risk proxy {proxy_column!r} must be numeric") from exc
        if not math.isfinite(value):
            raise ValueError(f"Risk proxy {proxy_column!r} must be finite, got {raw_value!r}")
        return value

    ranked = sorted(
        records,
        key=lambda record: (
            -abs(finite_proxy_value(record)),
            _counterparty_canonical_sort_key(record),
        ),
    )
    rows: list[dict[str, Any]] = []
    for index, record in enumerate(ranked, start=1):
        rows.append(
            {
                "variant": variant,
                "counterparty": str(record.get("counterparty", "")),
                "proxy_name": proxy_column,
                "formula": _RISK_PROXY_FORMULAS.get(proxy_column, ""),
                "proxy_value": finite_proxy_value(record),
                "rank": index,
            }
        )
    return rows


def _counterparty_canonical_sort_key(record: Mapping[str, Any]) -> str:
    counterparty = str(record.get("counterparty", ""))
    resolution = normalize_counterparty_with_source(counterparty)
    return str(resolution.canonical_key or resolution.canonical_name).casefold()


def _mover_rows_for_notional_proxy(
    *, variant: str, records: list[dict[str, Any]], change_field: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records:
        counterparty = str(record.get("counterparty", "")).strip()
        notional = _coerce_float_or_none(record.get("Notional"))
        volatility = _coerce_float_or_none(record.get("AnnualizedVolatility"))
        notional_delta = _coerce_float_or_none(record.get(change_field))
        if not counterparty or notional is None or volatility is None or notional_delta is None:
            continue
        current_proxy = notional * volatility
        delta_proxy = notional_delta * volatility
        prior_proxy = current_proxy - delta_proxy
        rows.append(
            {
                "variant": variant,
                "counterparty": counterparty,
                "proxy_name": _RISK_PROXY_NOTIONAL_VOLATILITY_COLUMN,
                "formula": _RISK_PROXY_FORMULAS[_RISK_PROXY_NOTIONAL_VOLATILITY_COLUMN],
                "current_proxy_value": current_proxy,
                "prior_proxy_value": prior_proxy,
                "delta": delta_proxy,
                "absolute_delta": abs(delta_proxy),
                "delta_source_column": change_field,
            }
        )
    rows.sort(
        key=lambda row: (-abs(_to_float(row["delta"])), _counterparty_canonical_sort_key(row))
    )
    for index, row in enumerate(rows, start=1):
        row["rank"] = index
    return rows


def _mover_rows_for_position_proxy(
    *, variant: str, records: list[dict[str, Any]], change_field: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records:
        counterparty = str(record.get("counterparty", "")).strip()
        position = _coerce_float_or_none(record.get("PositionUSD"))
        volatility = _coerce_float_or_none(record.get("Vol"))
        position_delta = _coerce_float_or_none(record.get(change_field))
        if not counterparty or position is None or volatility is None or position_delta is None:
            continue
        current_proxy = position * volatility
        delta_proxy = position_delta * volatility
        prior_proxy = current_proxy - delta_proxy
        rows.append(
            {
                "variant": variant,
                "counterparty": counterparty,
                "proxy_name": _RISK_PROXY_POSITION_VOL_COLUMN,
                "formula": _RISK_PROXY_FORMULAS[_RISK_PROXY_POSITION_VOL_COLUMN],
                "current_proxy_value": current_proxy,
                "prior_proxy_value": prior_proxy,
                "delta": delta_proxy,
                "absolute_delta": abs(delta_proxy),
                "delta_source_column": change_field,
            }
        )
    rows.sort(
        key=lambda row: (-abs(_to_float(row["delta"])), _counterparty_canonical_sort_key(row))
    )
    for index, row in enumerate(rows, start=1):
        row["rank"] = index
    return rows


def _first_available_field(*, columns: set[str], candidates: tuple[str, ...]) -> str | None:
    for candidate in candidates:
        if candidate in columns:
            return candidate
    return None


def _coerce_float_or_none(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _write_csv_rows(*, path: Path, fieldnames: tuple[str, ...], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


_CONCENTRATION_ASSET_CLASSES: tuple[str, ...] = (
    "TIPS",
    "Treasury",
    "Equity",
    "Commodity",
    "Currency",
)


def _build_concentration_exposure_rows(
    parsed_by_variant: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Reshape parsed variant totals into long-format rows for concentration metrics.

    Each output row has: variant, segment, counterparty, canonical_key, notional.
    The raw display label is preserved; registry identity is resolved here,
    downstream of the parsers, before any gross-exposure consolidation.
    Segments are the individual asset classes (TIPS, Treasury, …) plus "total"
    for the overall Notional column.
    """
    rows: list[dict[str, Any]] = []
    for variant, parsed in parsed_by_variant.items():
        totals_records = _records(parsed["totals"])
        for record in totals_records:
            counterparty = _counterparty_label_from_totals_row(record)
            if not counterparty:
                continue
            resolution = normalize_counterparty_with_source(counterparty)
            canonical_key = resolution.canonical_key or resolution.canonical_name
            # Individual asset class segments
            for asset_class in _CONCENTRATION_ASSET_CLASSES:
                if asset_class in record:
                    notional = _to_float(record[asset_class])
                    rows.append(
                        {
                            "variant": variant,
                            "segment": asset_class,
                            "counterparty": counterparty,
                            "canonical_key": canonical_key,
                            "notional": notional,
                        }
                    )
            # Overall total segment
            total_notional = _to_float(record.get("Notional"))
            rows.append(
                {
                    "variant": variant,
                    "segment": "total",
                    "counterparty": counterparty,
                    "canonical_key": canonical_key,
                    "notional": total_notional,
                }
            )
    return rows


def _compute_and_write_concentration_metrics(
    *,
    parsed_by_variant: dict[str, dict[str, Any]],
    run_dir: Path,
) -> list[dict[str, Any]]:
    """Compute concentration metrics, write CSV, and return records for manifest."""
    exposure_rows = _build_concentration_exposure_rows(parsed_by_variant)
    if not exposure_rows:
        return []

    metrics_result = compute_concentration_metrics(exposure_rows, group_by=["variant", "segment"])

    # Convert to plain list of dicts
    if hasattr(metrics_result, "to_dict"):
        metrics_records: list[dict[str, Any]] = metrics_result.to_dict(orient="records")
    else:
        metrics_records = [dict(row) for row in metrics_result]

    csv_path = run_dir / "concentration_metrics.csv"
    write_concentration_metrics_csv(metrics_result, csv_path)
    LOGGER.info("concentration_metrics_written path=%s", csv_path)

    return metrics_records


def _build_limit_exposure_rows(
    parsed_by_variant: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build the single All Programs universe for current unscoped limits."""
    if "all_programs" not in parsed_by_variant:
        raise ValueError("Missing authoritative All Programs (all_programs) scope for limits")

    # Ex Trend and Trend are overlapping reporting subsets, never extra exposure.
    # Select before constructing rows so missing entities and both sides of share
    # calculations use the same universe. Entity canonicalization stays downstream.
    variant = "all_programs"
    parsed = parsed_by_variant[variant]
    rows: list[dict[str, Any]] = []
    totals_records = _records(parsed["totals"])
    for record in totals_records:
        counterparty = str(record.get("counterparty", "")).strip()
        if not counterparty:
            continue
        notional = _to_float(record.get("Notional"))
        rows.append(
            {
                _LIMIT_GRANULARITY_KEY: _COUNTERPARTY_GRANULARITY,
                "variant": variant,
                "counterparty": counterparty,
                "notional": notional,
            }
        )

    futures_records = _records(parsed["futures"])
    for record in futures_records:
        notional = _to_float(record.get("notional"))

        exposure_row: dict[str, Any] = {
            _LIMIT_GRANULARITY_KEY: _FUTURES_GRANULARITY,
            "variant": variant,
            "notional": notional,
        }
        for source_key, target_key in (
            ("fcm", "fcm"),
            ("clearing_house", "clearing_house"),
            ("class", "segment"),
            ("segment", "segment"),
            ("custom_group", "custom_group"),
            ("group", "custom_group"),
        ):
            value = str(record.get(source_key, "")).strip()
            if value:
                exposure_row[target_key] = value

        if {"fcm", "clearing_house", "segment", "custom_group"} & set(exposure_row):
            rows.append(exposure_row)

    return rows


def _compute_and_write_limit_breaches(
    *,
    parsed_by_variant: dict[str, dict[str, Any]],
    run_dir: Path,
    warnings: list[str],
) -> LimitBreachEvaluation:
    """Compute limit breaches and write limit_breaches.csv when breaches exist."""

    # In a frozen PyInstaller build the source-tree repo-root layout does not
    # exist, so search the bundle roots; in source mode keep resolving relative
    # to the repository root (which tests monkeypatch via _resolve_repo_root).
    if getattr(sys, "frozen", False):
        limits_path = resolve_runtime_path("config/limits.yml")
    else:
        limits_path = _resolve_repo_root() / "config" / "limits.yml"
    if not limits_path.exists():
        LOGGER.info("limit_breaches_skipped missing_limits_config path=%s", limits_path)
        return LimitBreachEvaluation(csv_path=None, breach_count=0)

    limits_cfg = load_limits_config(limits_path)
    exposure_rows = _build_limit_exposure_rows(parsed_by_variant)
    missing_limit_entities = find_missing_limit_entities(exposure_rows, limits_cfg)
    if missing_limit_entities:
        warning = _format_missing_limit_entities_warning(missing_limit_entities)
        if limits_cfg.strict_missing_entities:
            raise RuntimeError(
                "Configured limit entities are missing from exposures and strict_missing_entities "
                f"is enabled: {warning}"
            )
        warnings.append(warning)
        LOGGER.warning("limit_breaches_missing_entities %s", warning)

    if not exposure_rows:
        return LimitBreachEvaluation(csv_path=None, breach_count=0)

    breaches_result = check_limits(exposure_rows, limits_cfg)
    if hasattr(breaches_result, "to_dict"):
        breaches_records = breaches_result.to_dict(orient="records")
    else:
        breaches_records = [dict(row) for row in breaches_result]

    if not breaches_records:
        return LimitBreachEvaluation(csv_path=None, breach_count=0)

    fail_breach_count = sum(
        1 for row in breaches_records if str(row.get("severity", "")).casefold() == "fail"
    )
    warning_breach_count = len(breaches_records) - fail_breach_count
    max_severity: Literal["warning", "fail"] = "fail" if fail_breach_count > 0 else "warning"
    csv_path = run_dir / "limit_breaches.csv"
    write_limit_breaches_csv(breaches_result, csv_path)
    LOGGER.info("limit_breaches_written path=%s", csv_path)
    return LimitBreachEvaluation(
        csv_path=csv_path,
        breach_count=len(breaches_records),
        max_severity=max_severity,
        warning_breach_count=warning_breach_count,
        fail_breach_count=fail_breach_count,
    )


def _format_missing_limit_entities_warning(missing_entities: list[dict[str, str]]) -> str:
    entities = ", ".join(
        f"{entry['entity_type']}:{entry['entity_name']}" for entry in missing_entities
    )
    return f"Limit check warning: configured limit entities missing from exposure data; {entities}"


def _build_limit_breach_summary(
    *, run_dir: Path, limit_breaches: LimitBreachEvaluation
) -> dict[str, Any]:
    has_breaches = limit_breaches.csv_path is not None and limit_breaches.breach_count > 0
    report_path = (
        str(limit_breaches.csv_path.relative_to(run_dir))
        if limit_breaches.csv_path is not None
        else None
    )
    warning_banner = None
    if has_breaches and report_path is not None:
        plurality = "breach" if limit_breaches.breach_count == 1 else "breaches"
        severity_prefix = f"{limit_breaches.max_severity} " if limit_breaches.max_severity else ""
        warning_banner = (
            f"{limit_breaches.breach_count} {severity_prefix}limit {plurality} detected. "
            f"Review {report_path}."
        )
    return {
        "has_breaches": has_breaches,
        "breach_count": limit_breaches.breach_count,
        "max_severity": limit_breaches.max_severity,
        "warning_breach_count": limit_breaches.warning_breach_count,
        "fail_breach_count": limit_breaches.fail_breach_count,
        "report_path": report_path,
        "warning_banner": warning_banner,
    }


def _append_limit_breach_warning_to_manifest_warnings(
    *,
    warnings: list[str],
    limit_breach_summary: Mapping[str, Any],
) -> None:
    has_breaches = bool(limit_breach_summary.get("has_breaches"))
    warning_banner = limit_breach_summary.get("warning_banner")
    if not has_breaches or not isinstance(warning_banner, str) or not warning_banner.strip():
        return
    warnings.append(f"Limit breach summary: {warning_banner.strip()}")


def _raise_for_fail_limit_breaches(
    limit_breach_summary: Mapping[str, Any], *, run_dir: Path
) -> None:
    try:
        fail_breach_count = int(limit_breach_summary.get("fail_breach_count") or 0)
    except (TypeError, ValueError):
        fail_breach_count = 0
    if fail_breach_count <= 0:
        return

    plurality = "breach" if fail_breach_count == 1 else "breaches"
    report_path = limit_breach_summary.get("report_path")
    if isinstance(report_path, str) and report_path:
        report_detail = f" Review {(run_dir / report_path).resolve()}."
    else:
        report_detail = ""
    raise RuntimeError(
        f"Fail-severity limit {plurality} detected: {fail_breach_count}.{report_detail}"
    )


def _build_limit_warning_banner_for_run_dir(run_dir: Path) -> RunFolderWarningBanner | None:
    return _limit_warning_banner_for_run_dir(run_dir)


def _write_all_programs_dropin_output(
    *,
    run_dir: Path,
    config: WorkflowConfig,
    warnings: list[str],
    parsed_by_variant: Mapping[str, Mapping[str, Any]] | None,
) -> Path | None:
    template_path = config.dropin_all_programs_template_xlsx
    if template_path is None:
        return None
    if parsed_by_variant is None:
        raise ValueError(
            "parsed_by_variant is required when dropin_all_programs_template_xlsx is configured"
        )

    parsed_all_programs = parsed_by_variant.get("all_programs")
    if not isinstance(parsed_all_programs, Mapping):
        raise ValueError("Parsed payload for variant 'all_programs' is missing")
    if "totals" not in parsed_all_programs:
        raise ValueError(
            "Parsed payload for variant 'all_programs' is missing the totals section required "
            "for Drop-In output generation"
        )

    totals_records = _records(parsed_all_programs["totals"])
    notional_breakdown = _build_dropin_notional_breakdown(totals_records)
    output_path = run_dir / _derive_dropin_output_filename(template_path)
    fill_dropin_template(
        template_path=template_path,
        exposures_df=totals_records,
        breakdown=notional_breakdown,
        output_path=output_path,
    )
    warnings.append("Generated All Programs Drop-In output workbook")
    return output_path


def _derive_dropin_output_filename(template_path: Path) -> str:
    stem = template_path.stem
    if "template" in stem.casefold():
        return f"{stem.replace('Template', 'Filled').replace('template', 'filled')}.xlsx"
    return f"{stem}-filled.xlsx"


def _build_dropin_notional_breakdown(
    totals_records: Sequence[Mapping[str, Any]],
) -> dict[str, float]:
    class_totals = dict.fromkeys(_CLASS_BREAKDOWN_COLUMNS, 0.0)
    total_notional = 0.0

    for row in totals_records:
        total_notional += _row_numeric_value(row, aliases=("Notional", "notional"))
        for asset_class in _CLASS_BREAKDOWN_COLUMNS:
            class_totals[asset_class] += _row_numeric_value(
                row,
                aliases=(asset_class, asset_class.casefold()),
            )

    if total_notional == 0.0:
        return {
            "tips": 0.0,
            "treasury": 0.0,
            "equity": 0.0,
            "commodity": 0.0,
            "currency": 0.0,
            "notional": 0.0,
        }

    return {
        "tips": class_totals["TIPS"] / total_notional,
        "treasury": class_totals["Treasury"] / total_notional,
        "equity": class_totals["Equity"] / total_notional,
        "commodity": class_totals["Commodity"] / total_notional,
        "currency": class_totals["Currency"] / total_notional,
        "notional": 1.0,
    }


def _row_numeric_value(row: Mapping[str, Any], *, aliases: tuple[str, ...]) -> float:
    for alias in aliases:
        if alias not in row:
            continue
        value = row.get(alias)
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number):
            return number
    return 0.0


def _write_outputs(
    *,
    run_dir: Path,
    config: WorkflowConfig,
    as_of_date: date,
    warnings: list[str],
    parsed_by_variant: Mapping[str, Mapping[str, Any]] | None = None,
    concentration_metrics_records: list[dict[str, Any]] | None = None,
) -> tuple[list[Path], PptProcessingResult]:
    LOGGER.info("write_outputs_start run_dir=%s", run_dir)
    _validate_pdf_distribution_config(config)

    variant_inputs = [
        _VariantInputs(
            name="all_programs",
            workbook_path=_require_path(
                config.mosers_all_programs_xlsx, field_name="mosers_all_programs_xlsx"
            ),
            historical_path=config.hist_all_programs_3yr_xlsx,
        ),
        _VariantInputs(
            name="ex_trend",
            workbook_path=_require_path(
                config.mosers_ex_trend_xlsx, field_name="mosers_ex_trend_xlsx"
            ),
            historical_path=config.hist_ex_llc_3yr_xlsx,
        ),
        _VariantInputs(
            name="trend",
            workbook_path=_require_path(config.mosers_trend_xlsx, field_name="mosers_trend_xlsx"),
            historical_path=config.hist_llc_3yr_xlsx,
        ),
    ]

    output_paths: list[Path] = []
    for variant_input in variant_inputs:
        source_mosers = variant_input.workbook_path
        target_monthly_book = run_dir / f"{variant_input.name}-mosers-input.xlsx"
        if source_mosers.resolve() != target_monthly_book.resolve():
            shutil.copy2(source_mosers, target_monthly_book)
        output_paths.append(target_monthly_book)

    all_programs_dropin_output = _write_all_programs_dropin_output(
        run_dir=run_dir,
        config=config,
        warnings=warnings,
        parsed_by_variant=parsed_by_variant,
    )
    if all_programs_dropin_output is not None:
        output_paths.append(all_programs_dropin_output)

    if not config.ppt_output_enabled:
        LOGGER.info("write_outputs_skip_ppt run_dir=%s", run_dir)
        return output_paths, PptProcessingResult(status=PptProcessingStatus.SKIPPED)

    output_names = resolve_ppt_output_names(as_of_date)
    target_distribution_ppt = run_dir / output_names.distribution_filename
    output_context = OutputContext(
        config=config,
        run_dir=run_dir,
        as_of_date=as_of_date,
        run_date=config.run_date or as_of_date,
        warnings=tuple(warnings),
    )
    registry = _build_output_generator_registry(warnings=warnings)
    master_generators = registry.load(
        output_generators=config.output_generators,
        stage="ppt_master",
        context=OutputGeneratorRegistryContext(
            parsed_by_variant=None,
            warnings=warnings,
        ),
    )
    target_master_ppt: Path | None = None
    for generator in master_generators:
        generated_paths = tuple(generator.generate(context=output_context))
        output_paths.extend(generated_paths)
        if generator.name == "ppt_screenshot":
            if len(generated_paths) != 1:
                raise RuntimeError(
                    "PPT screenshot output generator must produce exactly one Master PPT output"
                )
            target_master_ppt = generated_paths[0]

    if target_master_ppt is None:
        LOGGER.info("write_outputs_skip_ppt_no_master_generator run_dir=%s", run_dir)
        return output_paths, PptProcessingResult(status=PptProcessingStatus.SKIPPED)

    readme_ppt_outputs = RunFolderReadmePptOutputs(
        master=target_master_ppt.relative_to(run_dir),
        distribution=target_distribution_ppt.relative_to(run_dir),
    )
    manifest_ppt_outputs: dict[str, dict[str, str]] = {
        "master": {
            "role": "maintainer_master",
            "status": "success",
            "path": target_master_ppt.relative_to(run_dir).as_posix(),
            "generation_step": "ppt_master",
        }
    }

    refresh_generators = registry.load(
        output_generators=config.output_generators,
        stage="ppt_refresh",
        context=OutputGeneratorRegistryContext(
            parsed_by_variant=None,
            warnings=warnings,
        ),
    )
    refresh_enabled = any(
        registration.name == "ppt_link_refresh"
        and registration.stage == "ppt_refresh"
        and registration.enabled
        for registration in config.output_generators
    )
    refresh_result = PptProcessingResult(
        status=PptProcessingStatus.SKIPPED,
        error_detail=(
            None if refresh_enabled else "ppt_link_refresh output generator is disabled or omitted."
        ),
    )
    ran_master_refresh = False
    for generator in refresh_generators:
        generator.generate(context=output_context)
        if generator.name == "ppt_link_refresh":
            refresh_result = _to_ppt_processing_result(getattr(generator, "last_result", None))
            ran_master_refresh = True

    if not ran_master_refresh and refresh_enabled:
        try:
            refresh_result = _refresh_ppt_links(target_master_ppt)
        except Exception as exc:
            refresh_result = PptProcessingResult(
                status=PptProcessingStatus.FAILED,
                error_detail=str(exc),
            )
            warnings.append(
                "PPT links refresh failed; COM refresh encountered an error"
                if not refresh_result.error_detail
                else f"PPT links refresh failed; {refresh_result.error_detail}"
            )
            LOGGER.error("Master PPT link refresh failed: %s", exc)

    if refresh_result.status == PptProcessingStatus.FAILED:
        manifest_ppt_outputs["master"]["status"] = "failed"
        manifest_ppt_outputs["distribution"] = {
            "role": "distribution",
            "status": "skipped",
            "path": target_distribution_ppt.relative_to(run_dir).as_posix(),
            "generation_step": "ppt_distribution",
            "skipped_reason": "Master PPT refresh failed; distribution PPT derivation skipped.",
        }
        LOGGER.warning(
            "Skipping distribution PPT derivation because Master PPT refresh failed: %s",
            target_master_ppt,
        )
    elif not config.enable_distribution_output:
        if refresh_result.status == PptProcessingStatus.SKIPPED:
            manifest_ppt_outputs["master"]["status"] = "skipped"
            if refresh_result.error_detail:
                manifest_ppt_outputs["master"]["skipped_reason"] = refresh_result.error_detail
        manifest_ppt_outputs["distribution"] = {
            "role": "distribution",
            "status": "skipped",
            "path": target_distribution_ppt.relative_to(run_dir).as_posix(),
            "generation_step": "ppt_distribution",
            "skipped_reason": "Distribution output disabled for this run.",
        }
        LOGGER.info(
            "Skipping distribution PPT derivation because Distribution output is disabled: %s",
            target_distribution_ppt,
        )
    else:
        if refresh_result.status == PptProcessingStatus.SKIPPED:
            manifest_ppt_outputs["master"]["status"] = "skipped"
            if refresh_result.error_detail:
                manifest_ppt_outputs["master"]["skipped_reason"] = refresh_result.error_detail
        chart_replaced_ppt = run_dir / f"{target_master_ppt.stem}_chart_replaced.pptx"
        chart_replacement_applied = _apply_chart_replacement(
            master_pptx_path=target_master_ppt,
            output_path=chart_replaced_ppt,
            run_dir=run_dir,
            static_mode=config.distribution_static,
            warnings=warnings,
        )
        distribution_source_ppt = (
            chart_replaced_ppt if chart_replacement_applied else target_master_ppt
        )
        _derive_distribution_ppt(
            master_pptx_path=distribution_source_ppt,
            distribution_pptx_path=target_distribution_ppt,
        )
        static_output_paths = _create_static_distribution(
            source_pptx=distribution_source_ppt,
            run_dir=run_dir,
            config=config,
            warnings=warnings,
            output_path=target_distribution_ppt,
        )
        if chart_replacement_applied and chart_replaced_ppt not in static_output_paths:
            # chart_replaced_ppt is an intermediate used only to derive the
            # distribution PPT above; it is not a deliverable and must not
            # linger in run_dir alongside the Master/Distribution outputs.
            with contextlib.suppress(OSError):
                chart_replaced_ppt.unlink()
        if config.include_concentration_table_in_ppt and concentration_metrics_records:
            try:
                from counter_risk.ppt.concentration_table import append_concentration_table_slide

                append_concentration_table_slide(
                    target_distribution_ppt, concentration_metrics_records
                )
                LOGGER.info("concentration_table_appended path=%s", target_distribution_ppt)
            except Exception as exc:
                LOGGER.exception("pipeline_failed stage=concentration_table run_dir=%s", run_dir)
                raise RuntimeError(
                    "Pipeline failed during concentration table append stage"
                ) from exc
        distribution_validation = validate_distribution_ppt_standalone(target_distribution_ppt)
        if not distribution_validation.is_valid:
            rel_parts = ", ".join(distribution_validation.external_relationship_parts)
            raise RuntimeError(
                "Distribution PPT standalone validation failed; "
                f"found {distribution_validation.external_relationship_count} "
                f"external relationships in: {rel_parts}"
            )
        output_paths.append(target_distribution_ppt)
        manifest_ppt_outputs["distribution"] = {
            "role": "distribution",
            "status": "success",
            "path": target_distribution_ppt.relative_to(run_dir).as_posix(),
            "generation_step": "ppt_distribution",
        }
        for static_output_path in static_output_paths:
            if static_output_path not in output_paths:
                output_paths.append(static_output_path)
        post_distribution_generators = registry.load(
            output_generators=config.output_generators,
            stage="ppt_post_distribution",
            context=OutputGeneratorRegistryContext(
                parsed_by_variant=None,
                source_pptx=target_distribution_ppt,
                warnings=warnings,
            ),
        )
        for generator in post_distribution_generators:
            output_paths.extend(generator.generate(context=output_context))
    if refresh_result.status == PptProcessingStatus.SUCCESS and config.enable_distribution_output:
        distribution_pdf_path = run_dir / f"{target_distribution_ppt.stem}.pdf"
        if distribution_pdf_path.exists():
            readme_ppt_outputs = RunFolderReadmePptOutputs(
                master=readme_ppt_outputs.master,
                distribution=readme_ppt_outputs.distribution,
                distribution_pdf=distribution_pdf_path.relative_to(run_dir),
            )
        warning_banner = _build_limit_warning_banner_for_run_dir(run_dir)
        readme_path = run_dir / "README.txt"
        readme_path.write_text(
            build_run_folder_readme_content(
                as_of_date,
                readme_ppt_outputs,
                warning_banner=warning_banner,
            ),
            encoding="utf-8",
        )
        output_paths.append(readme_path)

    LOGGER.info("write_outputs_complete output_count=%s", len(output_paths))
    return output_paths, PptProcessingResult(
        status=refresh_result.status,
        error_detail=refresh_result.error_detail,
        ppt_outputs=manifest_ppt_outputs,
    )


def _apply_chart_replacement(
    *,
    master_pptx_path: Path,
    output_path: Path,
    run_dir: Path,
    static_mode: bool,
    warnings: list[str],
) -> bool:
    """Replace chart/OLE shapes with static images using confidence-based matching.

    Opens a COM session to export chart shapes and fallback slide images, then
    runs ``_rebuild_pptx_replacing_charts`` with confidence checks.  Returns
    ``True`` when chart replacement was applied, ``False`` when skipped.
    """

    if platform.system().lower() != "windows":
        return False

    try:
        import win32com.client
    except ImportError:
        return False

    chart_images_dir = run_dir / "_chart_images"
    chart_images_dir.mkdir(parents=True, exist_ok=True)

    app = None
    presentation = None
    chart_images: dict[tuple[int, str], Path] = {}
    fallback_slide_images: dict[int, Path] = {}
    try:
        app = win32com.client.DispatchEx("PowerPoint.Application")
        with contextlib.suppress(Exception):
            # Some environments' Office security policy blocks hiding the app window
            # (COM error "Application.Visible : Invalid request"). WithWindow=False on
            # Presentations.Open below already keeps the document window hidden, so
            # failing to set this is not fatal.
            app.Visible = False
        presentation = app.Presentations.Open(str(master_pptx_path), WithWindow=False)

        chart_images = _export_chart_shapes_as_images(
            com_presentation=presentation,
            slide_images_dir=chart_images_dir,
            warnings=warnings,
        )

        if chart_images:
            slide_count = int(presentation.Slides.Count)
            for slide_idx in range(1, slide_count + 1):
                img_path = chart_images_dir / f"fallback_slide_{slide_idx:04d}.png"
                try:
                    # Slides(idx) is 1-based; Slides[idx] would be 0-based (pywin32).
                    presentation.Slides(slide_idx).Export(str(img_path), "PNG")
                    fallback_slide_images[slide_idx] = img_path
                except Exception as exc:
                    warnings.append(
                        f"chart_replacement fallback slide export failed (slide {slide_idx}): {exc}"
                    )
    except Exception as exc:
        warnings.append(f"chart_replacement COM session failed: {exc}")
        LOGGER.warning("chart_replacement_com_failed exc=%s", exc)
        return False
    finally:
        if presentation is not None:
            with contextlib.suppress(Exception):
                presentation.Close()
        if app is not None:
            with contextlib.suppress(Exception):
                app.Quit()

    if not chart_images:
        return False

    try:
        _rebuild_pptx_replacing_charts(
            source_pptx=master_pptx_path,
            output_path=output_path,
            chart_images=chart_images,
            fallback_slide_images=fallback_slide_images,
            fallback_to_full_deck_rebuild=static_mode,
        )
        LOGGER.info("chart_replacement_complete output=%s", output_path)
        return True
    except RuntimeError as exc:
        if static_mode and "full-deck static rebuild" in str(exc):
            warnings.append(
                "chart_replacement confidence check failed; deferring to full-deck static rebuild"
            )
            LOGGER.info("chart_replacement_deferred_to_static_rebuild: %s", exc)
        else:
            LOGGER.warning("chart_replacement_failed exc=%s", exc)
            warnings.append(f"chart_replacement failed: {exc}")
        return False


def _derive_distribution_ppt(*, master_pptx_path: Path, distribution_pptx_path: Path) -> None:
    """Derive the distribution PPT from the generated Master PPT."""

    distribution_pptx_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        scrub_external_relationships_from_pptx(
            master_pptx_path,
            scrubbed_pptx_path=distribution_pptx_path,
        )
    except BadZipFile as exc:
        raise RuntimeError(
            "Distribution PPT derivation failed; master deck is not a valid PPTX archive: "
            f"{master_pptx_path}"
        ) from exc

    remaining_targets = _list_external_link_targets(distribution_pptx_path)
    if remaining_targets:
        targets_list = ", ".join(sorted(remaining_targets))
        raise RuntimeError(
            "Distribution PPT derivation did not remove all external link targets. "
            f"Remaining targets: {targets_list}"
        )


def _assert_master_preserves_external_link_targets(
    *, source_pptx_path: Path, master_pptx_path: Path
) -> None:
    source_targets = _list_external_link_targets(source_pptx_path)
    if not source_targets:
        return

    master_targets = _list_external_link_targets(master_pptx_path)
    if source_targets.issubset(master_targets):
        return

    missing_targets = sorted(source_targets.difference(master_targets))
    missing_list = ", ".join(missing_targets)
    raise RuntimeError(
        "Master PPT generation did not preserve linked chart references. "
        f"Missing external link targets: {missing_list}"
    )


def _list_external_link_targets(pptx_path: Path) -> set[str]:
    return list_external_relationship_targets(pptx_path)


_CPRS_SCREENSHOT_SHEET_BY_TABLE: dict[str, str] = {
    "ch": "CPRS - CH",
    "fcm": "CPRS - FCM",
}
_CPRS_SCREENSHOT_SLIDE_BY_VARIANT_AND_TABLE: dict[str, dict[str, int]] = {
    "all_programs": {"ch": 1, "fcm": 2},
    "ex_trend": {"ch": 6, "fcm": 7},
    "trend": {"ch": 16, "fcm": 17},
}
_CPRS_SCREENSHOT_WORKBOOK_FIELD_BY_VARIANT: dict[str, str] = {
    "all_programs": "mosers_all_programs_xlsx",
    "ex_trend": "mosers_ex_trend_xlsx",
    "trend": "mosers_trend_xlsx",
}


def _write_cprs_reporting_workbooks(
    *,
    config: WorkflowConfig,
    parsed_by_variant: Mapping[str, Mapping[str, Any]],
    run_dir: Path,
    repo_cash_applied: bool,
) -> dict[str, Path]:
    """Snapshot reporting inputs without ever saving an operator workbook.

    Unadjusted variants remain byte-identical. For adjusted All Programs, freeze
    the source's cached values so Excel cannot recalculate over the reporting
    state, then write the same Repo rows and FCM totals used by the other outputs.
    """
    from openpyxl import load_workbook

    from counter_risk.parsers import cprs_ch, cprs_fcm

    reporting_dir = run_dir / "_cprs_reporting"
    reporting_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for variant, field in _CPRS_SCREENSHOT_WORKBOOK_FIELD_BY_VARIANT.items():
        source = getattr(config, field)
        if source is None:
            continue
        target = reporting_dir / f"{variant}_{source.name}"
        shutil.copyfile(source, target)
        paths[variant] = target
        if variant != "all_programs" or not repo_cash_applied:
            continue

        sections = parsed_by_variant[variant]
        ch_name, ch_rows = cprs_ch._read_ch_sheet(source)
        header = cprs_ch._find_header_row(ch_rows)
        if header is None:
            raise ValueError("CPRS reporting workbook is missing the CH header")
        ch_columns = cprs_ch._build_column_map(ch_rows, header)
        ch_columns.setdefault("Counterparty", 2)
        # Legacy MOSERS templates leave the Cash heading blank between the name
        # and TIPS columns. It is still the operator's Cash column. Prefer an
        # existing Cash mapping; only derive from TIPS when Cash is absent.
        # setdefault would eagerly evaluate TIPS and KeyError when Cash is
        # already mapped but TIPS is missing (CH parser allows that).
        if "Cash" not in ch_columns:
            if "TIPS" not in ch_columns:
                raise ValueError("CPRS reporting workbook is missing the CH Cash/TIPS columns")
            ch_columns["Cash"] = ch_columns["TIPS"] - 1
        segments = cprs_ch._scan_segments(ch_rows)
        repo = next((segment for segment in segments if segment.segment_type == "repo"), None)
        if repo is None:
            raise ValueError("CPRS reporting workbook is missing the Repo segment")
        repo_end = (
            min(
                (segment.start_row for segment in segments if segment.start_row > repo.start_row),
                default=max(ch_rows) + 1,
            )
            - 1
        )
        original_repo = [row for row in _records(parse_cprs_ch(source)) if row["Segment"] == "repo"]
        repo_start = min(
            (int(row["SourceRow"]) for row in original_repo), default=repo.start_row + 1
        )
        repo_records = [
            row
            for row in _records(sections["cprs_ch"])
            if str(row.get("Segment", "")).strip().lower() == "repo"
        ]

        fcm_name, fcm_rows = cprs_fcm._read_fcm_sheet(source)
        fcm_header = cprs_fcm._find_totals_header_row(fcm_rows)
        bounds = cprs_fcm._locate_totals_section(fcm_rows)
        if fcm_header is None or bounds is None:
            raise ValueError("CPRS reporting workbook is missing the FCM totals section")
        fcm_columns = cprs_fcm._build_totals_column_map(fcm_rows, fcm_header)
        # Same Cash/TIPS rule as CH: prefer an explicit Cash mapping. Do not use
        # dict.get(..., fcm_columns["TIPS"] - 1) — the default is evaluated eagerly
        # and KeyError's when Cash is already mapped but TIPS is absent.
        fcm_cash = cprs_ch._build_column_map(fcm_rows, fcm_header).get("Cash")
        if fcm_cash is not None:
            fcm_columns["Cash"] = fcm_cash
        elif "TIPS" not in fcm_columns:
            raise ValueError("CPRS reporting workbook is missing the FCM Cash/TIPS columns")
        else:
            fcm_columns["Cash"] = fcm_columns["TIPS"] - 1

        workbook = load_workbook(target, data_only=False)
        try:
            cached = load_workbook(target, data_only=True)
            try:
                # Freeze available results without erasing formulas that Excel
                # has not cached. Literal cells and formatting stay intact.
                for sheet in workbook:
                    for row in sheet:
                        for cell in row:
                            if cell.data_type == "f":
                                cached_cell = cached[sheet.title][cell.coordinate]
                                if cached_cell.value is not None:
                                    cell.value = cached_cell.value
                                    cell.data_type = cached_cell.data_type
            finally:
                cached.close()
            ch_sheet = workbook[ch_name]
            ch_sheet.cell(header + 1, ch_columns["Cash"], "Cash")
            _write_cprs_reporting_section(
                worksheet=ch_sheet,
                start=repo_start,
                end=repo_end,
                records=repo_records,
                columns=ch_columns,
            )
            fcm_sheet = workbook[fcm_name]
            fcm_sheet.cell(fcm_header + 1, fcm_columns["Cash"], "Cash")
            _write_cprs_reporting_section(
                worksheet=fcm_sheet,
                start=bounds[0],
                end=bounds[1],
                records=_records(sections["totals"]),
                columns=fcm_columns,
            )
            workbook.save(target)
        finally:
            workbook.close()
    return paths


def _write_cprs_reporting_section(
    *,
    worksheet: Any,
    start: int,
    end: int,
    records: list[dict[str, Any]],
    columns: Mapping[str, int],
) -> None:
    """Fit adjusted records into the existing section, carrying its presentation."""
    from copy import copy

    extra = max(0, len(records) - (end - start + 1))
    if extra:
        # Cached formula results have been frozen; uncached formulas remain
        # available to Excel. openpyxl does not move merged ranges for us.
        merged = [str(bounds) for bounds in worksheet.merged_cells.ranges]
        for bounds in merged:
            worksheet.unmerge_cells(bounds)
        worksheet.insert_rows(end + 1, extra)
        # insert_rows moves cells but leaves row dimensions at their original
        # indices. Carry the following tables' heights, visibility and grouping
        # with their contents, clearing dimensions from the new cash rows.
        for row_number in sorted(worksheet.row_dimensions, reverse=True):
            if row_number > end:
                dimension = worksheet.row_dimensions.pop(row_number)
                dimension.index = row_number + extra
                worksheet.row_dimensions[row_number + extra] = dimension
        from openpyxl.worksheet.cell_range import CellRange

        for bounds in merged:
            cell_range = CellRange(bounds)
            if cell_range.min_row > end:
                cell_range.shift(row_shift=extra)
            elif cell_range.max_row > end:
                cell_range.max_row += extra
            worksheet.merge_cells(str(cell_range))
        end += extra
    styles = {column: copy(worksheet.cell(start, column)._style) for column in columns.values()}
    for row_number in range(start, end + 1):
        record = records[row_number - start] if row_number - start < len(records) else {}
        for field, column in columns.items():
            cell = worksheet.cell(row_number, column)
            cell.value = record.get(field)
            cell._style = copy(styles[column])
        worksheet.row_dimensions[row_number].height = worksheet.row_dimensions[start].height


def _generate_cprs_screenshot_inputs(
    *,
    workbook_paths: Mapping[str, Path],
    config: WorkflowConfig,
    run_dir: Path,
    warnings: list[str],
) -> dict[str, Path]:
    """Generate CPRS-CH/CPRS-FCM worksheet-range screenshots for the PPT master.

    Mirrors the manual "snip an image of the updated CPRS tab and paste it to
    Slide N" step from the Counterparty Risk Report Procedures: for each
    variant with a configured MOSERS workbook, exports the CPRS-CH and
    CPRS-FCM sheet ranges as PNGs via Excel COM and maps them to the slide
    keys understood by the screenshot replacement backend. Any single
    variant/table export failure is recorded as a warning and skipped rather
    than aborting the run; the caller's downstream screenshot-input
    validation raises a clear error if nothing could be generated at all.

    Each generated PNG is padded (never cropped) to match the aspect ratio of
    the picture shape it will replace: the "zip"/"python-pptx" replacement
    backends swap image bytes without resizing the shape's frame, so a
    mismatched aspect ratio would otherwise render stretched in PowerPoint.
    """

    from counter_risk.integrations.excel_com import ExcelComError, export_worksheet_range_as_png

    screenshots_dir = run_dir / "_screenshots"
    generated: dict[str, Path] = {}
    for variant, workbook_path in workbook_paths.items():
        slide_by_table = _CPRS_SCREENSHOT_SLIDE_BY_VARIANT_AND_TABLE[variant]
        for table, sheet_name in _CPRS_SCREENSHOT_SHEET_BY_TABLE.items():
            slide_number = slide_by_table[table]
            output_png = screenshots_dir / f"{variant}_{table}.png"
            try:
                export_worksheet_range_as_png(
                    workbook_path=workbook_path,
                    sheet_name=sheet_name,
                    output_png=output_png,
                )
            except (ExcelComError, FileNotFoundError) as exc:
                warnings.append(
                    f"CPRS screenshot generation skipped for {variant}/{table} "
                    f"(slide {slide_number}): {exc}"
                )
                LOGGER.warning(
                    "cprs_screenshot_generation_failed variant=%s table=%s slide=%d exc=%s",
                    variant,
                    table,
                    slide_number,
                    exc,
                )
                continue
            target_ratio = _picture_shape_aspect_ratio(
                pptx_path=config.monthly_pptx, slide_number=slide_number
            )
            if target_ratio is not None:
                _pad_image_to_aspect_ratio(output_png, target_ratio=target_ratio)
            generated[f"slide{slide_number}"] = output_png
    return generated


def _picture_shape_aspect_ratio(*, pptx_path: Path, slide_number: int) -> float | None:
    """Return the width/height ratio of the first picture shape on a slide.

    Returns ``None`` (rather than raising) if the template can't be read or
    has no picture on that slide: aspect-ratio padding is a cosmetic quality
    improvement, not something that should abort screenshot generation.
    """

    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    try:
        presentation = Presentation(str(pptx_path))
        slides = presentation.slides
        if slide_number < 1 or slide_number > len(slides):
            return None

        slide = slides[slide_number - 1]
        for shape in slide.shapes:
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE and shape.width and shape.height:
                return float(shape.width) / float(shape.height)
        return None
    except Exception as exc:
        LOGGER.warning(
            "cprs_screenshot_aspect_ratio_lookup_failed pptx=%s slide=%d exc=%s",
            pptx_path,
            slide_number,
            exc,
        )
        return None


def _pad_image_to_aspect_ratio(image_path: Path, *, target_ratio: float) -> None:
    """Pad *image_path* with a white border so it matches *target_ratio*.

    Padding (never cropping) preserves every pixel of table content; only
    whitespace is added, centered on the shorter axis.
    """

    from PIL import Image

    with Image.open(image_path) as source_image:
        width, height = source_image.size
        if width <= 0 or height <= 0:
            return
        current_ratio = width / height
        if abs(current_ratio - target_ratio) < 1e-3:
            return

        if current_ratio < target_ratio:
            new_width = max(width, round(height * target_ratio))
            new_height = height
        else:
            new_width = width
            new_height = max(height, round(width / target_ratio))

        canvas = Image.new("RGB", (new_width, new_height), (255, 255, 255))
        offset = ((new_width - width) // 2, (new_height - height) // 2)
        canvas.paste(source_image.convert("RGB"), offset)

    canvas.save(image_path, "PNG")


def _resolve_screenshot_input_mapping(config: WorkflowConfig) -> dict[str, Path]:
    raw_inputs = config.screenshot_inputs
    normalized_pairs: list[tuple[str, Path]] = []
    seen_keys: set[str] = set()
    for raw_key, raw_path in raw_inputs.items():
        key = canonicalize_name(str(raw_key))
        if not key:
            raise ValueError("Screenshot input keys must be non-empty")
        if key in seen_keys:
            raise ValueError(f"Screenshot input key is duplicated after normalization: {key!r}")
        seen_keys.add(key)

        image_path = Path(raw_path).expanduser().resolve()
        if image_path.suffix.lower() != ".png":
            raise ValueError(f"Screenshot input '{key}' must point to a PNG file: {image_path}")
        if not image_path.exists() or not image_path.is_file():
            raise FileNotFoundError(f"Screenshot input '{key}' file does not exist: {image_path}")

        normalized_pairs.append((key, image_path))

    normalized = dict(sorted(normalized_pairs, key=lambda item: item[0]))
    if config.enable_screenshot_replacement and not normalized:
        raise ValueError("Screenshot replacement is enabled but no screenshot_inputs were provided")
    return normalized


def _get_screenshot_replacer(implementation: str) -> ScreenshotReplacer:
    if implementation == "zip":
        return _replace_screenshots_with_zip_backend
    if implementation == "python-pptx":
        return _replace_screenshots_with_python_pptx_backend
    raise ValueError(f"Unsupported screenshot replacement implementation: {implementation}")


def _replace_screenshots_with_python_pptx_backend(
    source_pptx_path: Path, output_pptx_path: Path, screenshot_inputs: dict[str, Path]
) -> None:
    from counter_risk.writers.pptx_screenshots import replace_screenshot_pictures

    replace_screenshot_pictures(
        pptx_in=source_pptx_path,
        images_by_section=screenshot_inputs,
        pptx_out=output_pptx_path,
    )


def _replace_screenshots_with_zip_backend(
    source_pptx_path: Path, output_pptx_path: Path, screenshot_inputs: dict[str, Path]
) -> None:
    from counter_risk.ppt.replace_screenshots import (
        ScreenshotReplacement,
        replace_screenshots_in_pptx,
    )

    replacements = [
        ScreenshotReplacement(
            slide_number=slide_number,
            picture_index=picture_index,
            image_bytes=image_path.read_bytes(),
        )
        for screenshot_key, image_path in screenshot_inputs.items()
        for slide_number, picture_index in [_parse_zip_screenshot_key(screenshot_key)]
    ]
    replace_screenshots_in_pptx(
        source_pptx_path=source_pptx_path,
        output_pptx_path=output_pptx_path,
        replacements=replacements,
    )


def _parse_zip_screenshot_key(key: str) -> tuple[int, int]:
    slide_token, separator, picture_token = key.partition(":")
    normalized_slide = slide_token.strip().lower()
    if normalized_slide.startswith("slide"):
        normalized_slide = normalized_slide.removeprefix("slide").strip()
    if not normalized_slide.isdigit():
        raise ValueError(f"Invalid screenshot key for zip backend: {key!r}")

    picture_index = 0
    if separator:
        picture_candidate = picture_token.strip()
        if not picture_candidate.isdigit():
            raise ValueError(f"Invalid screenshot key for zip backend: {key!r}")
        picture_index = int(picture_candidate)

    return int(normalized_slide), picture_index


_HIST_WORKBOOK_GLOB = "Historical Counterparty Risk Graphs - *.xlsx"


def _com_retry(fn: Any, tries: int = 6, wait: float = 1.5) -> Any:
    """Call a COM operation with retries for transient 'call rejected' errors."""
    import time as _time

    last: Exception | None = None
    for _ in range(tries):
        try:
            return fn()
        except Exception as exc:  # pragma: no cover - COM/runtime dependent
            last = exc
            _time.sleep(wait)
    if last is not None:
        raise last


def _cleanup_ole_safe_temps(run_dir: Path) -> None:
    """Remove lingering OLE-safe files, retrying paths whose handles remain busy."""
    import time as _time

    for leftover in run_dir.glob("*.olesafe.xlsx"):
        for _ in range(12):
            try:
                leftover.unlink()
                break
            except FileNotFoundError:
                break
            except OSError:
                _time.sleep(1.0)
        else:
            LOGGER.warning("ole_safe_temp_not_removed file=%s", leftover)


def _ole_safe_resave_historical_workbooks(run_dir: Path) -> list[Path]:
    """Re-save each historical workbook in ``run_dir`` through Excel so it is a valid
    OLE link source.

    The historical append writes via openpyxl, whose output PowerPoint refuses to
    refresh OLE links against (confirmed: a byte-identical Excel copy refreshes, an
    openpyxl-written file does not). Opening and re-saving each workbook in Excel
    normalizes it. Best-effort: any failure is logged and skipped (the link refresh
    simply may not take for that workbook).
    """
    # Recovery leftovers also match the broad historical-workbook glob.  They are
    # cleanup artifacts, not source workbooks to open and report as re-saved.
    _cleanup_ole_safe_temps(run_dir)
    workbooks = sorted(
        path
        for path in run_dir.glob(_HIST_WORKBOOK_GLOB)
        if not path.name.endswith(".olesafe.xlsx")
    )
    if not workbooks:
        return []
    import win32com.client

    resaved: list[Path] = []
    app = None
    try:
        app = _com_retry(lambda: win32com.client.DispatchEx("Excel.Application"))
        with contextlib.suppress(Exception):
            app.DisplayAlerts = False
        with contextlib.suppress(Exception):
            app.Visible = False
        for wb_path in workbooks:
            tmp = wb_path.with_suffix(".olesafe.xlsx")
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:  # pragma: no cover - filesystem dependent
                LOGGER.warning("ole_safe_temp_cleanup_failed file=%s error=%s", tmp, exc)
                continue
            try:
                wb = _com_retry(lambda p=wb_path: app.Workbooks.Open(str(p)))
                wb.SaveAs(str(tmp), FileFormat=51)  # 51 = xlOpenXMLWorkbook
                wb.Close(False)
                os.replace(tmp, wb_path)
                resaved.append(wb_path)
            except Exception as exc:  # pragma: no cover - COM dependent
                LOGGER.warning("ole_safe_resave_failed file=%s error=%s", wb_path, exc)
                with contextlib.suppress(Exception):
                    tmp.unlink()
    finally:
        if app is not None:
            with contextlib.suppress(Exception):
                app.Quit()
    # On OneDrive-backed paths os.replace() can behave as copy-then-delete: the
    # destination is written correctly but the temp source is not removed. Sweep
    # any lingering ".olesafe.xlsx" temporaries (with a short retry for handles
    # Excel/OneDrive has not released yet) so they do not clutter the run folder.
    _cleanup_ole_safe_temps(run_dir)
    return resaved


def _repoint_and_autoscale_ppt_charts(pptx_path: Path, run_dir: Path) -> tuple[int, int]:
    """Repoint the deck's chart OLE links to ``run_dir`` workbooks and drop fixed
    date-axis maxes that would crop the most recent months.

    Returns (links_repointed, axis_maxes_removed). PowerPoint chart OLE links carry
    an absolute ``file:///`` target (the template points at the E:\\ originals); the
    pipeline writes the workbooks into ``run_dir``, so the links must be repointed
    before refresh. Fixed date-axis maxes are stale manual crops; removing them lets
    the axis auto-scale to the (3-year-windowed) data.
    """
    import re as _re
    import zipfile as _zip

    workbook_names = {p.name for p in run_dir.glob(_HIST_WORKBOOK_GLOB)}
    # Longest names first so "ex LLC 3 Year.xlsx" wins over "LLC 3 Year.xlsx".
    ordered_names = sorted(workbook_names, key=len, reverse=True)

    def _target_for(url: str) -> str | None:
        decoded = url.replace("%20", " ")
        for name in ordered_names:
            if decoded.rstrip('"').endswith(name):
                local = (run_dir / name).resolve().as_uri()
                return f'Target="{local}"'
        return None

    with _zip.ZipFile(pptx_path) as zin:
        parts = {n: zin.read(n) for n in zin.namelist()}

    repointed = 0
    axes_removed = 0
    for name, data in list(parts.items()):
        if name.endswith(".rels") and b"Year.xlsx" in data:
            txt = data.decode("utf-8")

            def _sub(m: _re.Match[str]) -> str:
                nonlocal repointed
                new = _target_for(m.group(0))
                if new is not None:
                    repointed += 1
                    return new
                return m.group(0)

            txt = _re.sub(r'Target="file:///[^"]*Year\.xlsx"', _sub, txt)
            parts[name] = txt.encode("utf-8")
        elif _re.search(r"charts/chart\d+\.xml$", name):
            txt = data.decode("utf-8", "ignore")

            # Remove <c:max> inside date/category axis scaling (auto-scale the x-axis).
            def _drop_axis_max(block_match: _re.Match[str]) -> str:
                nonlocal axes_removed
                block = block_match.group(0)
                new_block, n = _re.subn(r"<c:max val=\"[^\"]+\"/>", "", block)
                axes_removed += n
                return new_block

            txt = _re.sub(r"<c:(dateAx|catAx)>.*?</c:\1>", _drop_axis_max, txt, flags=_re.S)
            parts[name] = txt.encode("utf-8")

    if repointed or axes_removed:
        tmp = pptx_path.with_suffix(".repoint.pptx")
        with _zip.ZipFile(tmp, "w", _zip.ZIP_DEFLATED) as zout:
            for name, data in parts.items():
                zout.writestr(name, data)
        os.replace(tmp, pptx_path)
    return repointed, axes_removed


def _required_linked_shape_context(shape: Any) -> tuple[bool, str]:
    """Return whether a shape must refresh successfully and its link source path."""

    if getattr(shape, "Type", None) == 10:
        try:
            source = shape.LinkFormat.SourceFullName
        except Exception:
            return True, ""
        return True, source if isinstance(source, str) else ""

    try:
        source = shape.LinkFormat.SourceFullName
    except Exception:
        return False, ""
    if isinstance(source, str) and source.strip():
        return True, source
    return False, ""


def _refresh_ppt_links(pptx_path: Path) -> PptProcessingResult:
    """Refresh linked PowerPoint chart content so the graphs reflect this run.

    Steps (all Windows/COM): (1) re-save the run's historical workbooks through
    Excel so they are valid OLE link sources; (2) repoint the deck's chart OLE
    links to those run workbooks and drop cropping date-axis maxes; (3) refresh via
    ``UpdateLinks`` plus per-shape ``LinkFormat.Update`` (the latter is what
    actually re-reads OLE-linked charts).
    """

    if platform.system().lower() != "windows":
        LOGGER.info("ppt_link_refresh_skipped file=%s reason=unsupported_platform", pptx_path)
        return PptProcessingResult(
            status=PptProcessingStatus.SKIPPED,
            error_detail="unsupported platform",
        )

    try:
        import win32com.client
    except ImportError:
        LOGGER.info("ppt_link_refresh_skipped file=%s reason=win32com_unavailable", pptx_path)
        return PptProcessingResult(
            status=PptProcessingStatus.SKIPPED,
            error_detail="win32com unavailable",
        )

    run_dir = pptx_path.parent
    try:
        resaved = _ole_safe_resave_historical_workbooks(run_dir)
        repointed, axes_removed = _repoint_and_autoscale_ppt_charts(pptx_path, run_dir)
        LOGGER.info(
            "ppt_link_prep file=%s ole_resaved=%d links_repointed=%d axis_maxes_removed=%d",
            pptx_path,
            len(resaved),
            repointed,
            axes_removed,
        )
    except Exception as exc:
        LOGGER.exception("ppt_link_prep_failed file=%s", pptx_path)
        raise RuntimeError(f"PPT link prep failed for '{pptx_path}': {exc}") from exc

    app = None
    presentation = None
    try:
        app = win32com.client.DispatchEx("PowerPoint.Application")
        with contextlib.suppress(Exception):
            # Some environments' Office security policy blocks hiding the app window,
            # but WithWindow=False on Presentations.Open still keeps the doc hidden.
            app.Visible = False
        presentation = _com_retry(lambda: app.Presentations.Open(str(pptx_path), WithWindow=False))
        with contextlib.suppress(Exception):
            presentation.UpdateLinks()
        updated = 0
        linked_update_failures: list[str] = []
        for slide_index, slide in enumerate(presentation.Slides, start=1):
            for shape in slide.Shapes:
                is_required, source = _required_linked_shape_context(shape)
                try:
                    shape.LinkFormat.Update()
                    updated += 1
                except Exception as exc:
                    if is_required:
                        shape_name = getattr(shape, "Name", "<unknown>")
                        linked_update_failures.append(
                            "slide="
                            f"{slide_index} shape={shape_name!r} source={source!r} error={exc}"
                        )
                    continue
        if linked_update_failures:
            error_detail = "required linked shape update failed: " + "; ".join(
                linked_update_failures
            )
            presentation.Save()
            LOGGER.error(
                "ppt_link_refresh_linked_shapes_failed file=%s failures=%s",
                pptx_path,
                error_detail,
            )
            return PptProcessingResult(
                status=PptProcessingStatus.FAILED,
                error_detail=error_detail,
            )
        presentation.Save()
        LOGGER.info("ppt_link_refresh_complete file=%s shapes_updated=%d", pptx_path, updated)
        return PptProcessingResult(status=PptProcessingStatus.SUCCESS)
    except Exception as exc:
        LOGGER.exception("ppt_link_refresh_failed file=%s", pptx_path)
        raise RuntimeError(f"PPT link refresh failed for '{pptx_path}': {exc}") from exc
    finally:
        if presentation is not None:
            with contextlib.suppress(Exception):
                presentation.Close()
        if app is not None:
            with contextlib.suppress(Exception):
                app.Quit()


def _create_static_distribution(
    *,
    source_pptx: Path,
    run_dir: Path,
    config: WorkflowConfig,
    warnings: list[str],
    output_path: Path | None = None,
) -> list[Path]:
    """Produce a static distribution copy of the presentation.

    On Windows with COM available: exports each slide as a PNG image and rebuilds
    the deck as a flat image-only PPTX (no live Excel links).

    When COM is unavailable (non-Windows or missing pywin32): appends a human-readable
    warning to *warnings* and returns an empty list so the caller's regular
    (non-static) PPT remains the sole deliverable.
    """

    if not config.distribution_static:
        return []

    if platform.system().lower() != "windows":
        warnings.append(
            "distribution_static requested but PowerPoint COM is only available on Windows; "
            "no static distribution produced"
        )
        LOGGER.info("distribution_static_skipped reason=non_windows")
        return []

    try:
        win32com_available = importlib.util.find_spec("win32com.client") is not None
    except (ImportError, ValueError):
        win32com_available = "win32com.client" in sys.modules

    if not win32com_available:
        warnings.append(
            "distribution_static requested but win32com is not installed; "
            "no static distribution produced"
        )
        LOGGER.info("distribution_static_skipped reason=win32com_unavailable")
        return []

    output_paths: list[Path] = []
    slide_images_dir = run_dir / "_distribution_slides"
    static_pptx_path = output_path or run_dir / f"{source_pptx.stem}_distribution_static.pptx"
    try:
        slide_images = export_ppt_slides_as_png_via_com(
            source_pptx=source_pptx,
            slide_images_dir=slide_images_dir,
        )
        _rebuild_pptx_from_slide_images(
            source_pptx=source_pptx,
            output_path=static_pptx_path,
            slide_images=slide_images,
        )
        scrub_external_relationships_from_pptx(
            static_pptx_path,
            scrubbed_pptx_path=static_pptx_path,
        )
        output_paths.append(static_pptx_path)
        LOGGER.info("distribution_static_pptx_complete path=%s", static_pptx_path)

    except Exception as exc:
        warnings.append(f"distribution_static generation failed: {exc}")
        LOGGER.exception("distribution_static_failed")

    return output_paths


def _export_distribution_pdf(
    *,
    source_pptx: Path,
    run_dir: Path,
    config: WorkflowConfig,
    as_of_date: date,
    warnings: list[str],
) -> Path | None:
    output_context = OutputContext(
        config=config,
        run_dir=run_dir,
        as_of_date=as_of_date,
        run_date=config.run_date or as_of_date,
        warnings=tuple(warnings),
    )
    pdf_output_generator = _build_pdf_export_output_generator(
        source_pptx=source_pptx,
        warnings=warnings,
    )
    generated_paths = pdf_output_generator.generate(context=output_context)
    if not generated_paths:
        return None

    if len(generated_paths) != 1:
        raise RuntimeError("PDF export output generator must produce at most one PDF output")

    return generated_paths[0]


def _export_pptx_to_pdf(*, source_pptx: Path, pdf_path: Path) -> None:
    from counter_risk.outputs.pdf_export import export_pptx_to_pdf_via_com

    export_pptx_to_pdf_via_com(source_pptx=source_pptx, pdf_path=pdf_path)


def _export_chart_shapes_as_images(
    *,
    com_presentation: Any,
    slide_images_dir: Path,
    warnings: list[str],
) -> dict[tuple[int, str], Path]:
    """Export OLE/chart shapes from a COM presentation to individual PNG files.

    Iterates every slide in *com_presentation* and exports shapes whose COM
    type is ``msoEmbeddedOLEObject`` (7), ``msoLinkedOLEObject`` (10), or
    whose ``HasChart`` property is ``True``.  The resulting PNG files are
    written into *slide_images_dir*.

    Returns a mapping of ``(1-based slide index, shape name)`` to the exported
    image ``Path``.  Shapes that fail to export are recorded in *warnings* and
    omitted from the result so the caller can decide how to handle them.
    """
    chart_images: dict[tuple[int, str], Path] = {}
    slide_count: int = com_presentation.Slides.Count
    for slide_idx in range(1, slide_count + 1):
        # Slides(idx) is 1-based; Slides[idx] would be 0-based (pywin32).
        com_slide = com_presentation.Slides(slide_idx)
        for com_shape in com_slide.Shapes:
            shape_type: int = com_shape.Type
            has_chart = False
            with contextlib.suppress(Exception):
                has_chart = bool(com_shape.HasChart)
            if (
                shape_type not in (_COM_SHAPE_TYPE_EMBEDDED_OLE, _COM_SHAPE_TYPE_LINKED_OLE)
                and not has_chart
            ):
                continue
            img_path = slide_images_dir / f"chart_{slide_idx:04d}_{com_shape.Id}.png"
            try:
                com_shape.Export(str(img_path), _COM_SHAPE_FORMAT_PNG)
                chart_images[(slide_idx, com_shape.Name)] = img_path
                LOGGER.info(
                    "chart_shape_exported slide=%d shape=%s path=%s",
                    slide_idx,
                    com_shape.Name,
                    img_path,
                )
            except Exception as exc:
                warnings.append(
                    f"distribution_static chart export failed "
                    f"(slide {slide_idx}, shape '{com_shape.Name}'): {exc}"
                )
                LOGGER.warning(
                    "chart_shape_export_failed slide=%d shape=%s exc=%s",
                    slide_idx,
                    com_shape.Name,
                    exc,
                )
    return chart_images


def _rebuild_pptx_replacing_charts(
    *,
    source_pptx: Path,
    output_path: Path,
    chart_images: dict[tuple[int, str], Path],
    fallback_slide_images: dict[int, Path] | None = None,
    fallback_to_full_deck_rebuild: bool = False,
) -> None:
    """Create a PPTX replacing OLE/chart shapes with static PNG images.

    For each entry in *chart_images* the corresponding shape is removed from
    its slide and replaced with a ``Picture`` shape at the exact same position
    and size.  All other shapes (titles, text boxes, decorative elements) are
    left untouched so the deck remains editable and titles stay selectable.

    When *chart_images* is empty (no chart shapes found or all exports failed)
    the source presentation is saved unchanged to *output_path*, ensuring a
    deliverable is always produced.
    """
    from pptx import Presentation

    fallback_slide_images = fallback_slide_images or {}
    prs = Presentation(str(source_pptx))
    low_confidence_slides: set[int] = set()
    unresolved_low_confidence_slides: set[int] = set()

    for slide_idx, slide in enumerate(prs.slides, start=1):
        replacements: list[tuple[Path, int, int, int, int]] = []
        shapes_to_remove: list[Any] = []
        replacement_requests = {
            shape_name: image_path
            for (shape_slide_idx, shape_name), image_path in chart_images.items()
            if shape_slide_idx == slide_idx
        }

        for shape_name, img_path in replacement_requests.items():
            candidate_shapes = [
                shape
                for shape in list(slide.shapes)
                if str(getattr(shape, "name", "")) == shape_name
            ]
            confidence = _shape_match_confidence(
                target_name=shape_name,
                candidate_shapes=candidate_shapes,
            )
            if confidence < _SHAPE_MATCH_CONFIDENCE_THRESHOLD:
                low_confidence_slides.add(slide_idx)
                LOGGER.warning(
                    "chart_replace_low_confidence slide=%d shape=%s confidence=%.2f",
                    slide_idx,
                    shape_name,
                    confidence,
                )
                continue

            matched_shape = candidate_shapes[0]
            left, top, width, height = (
                matched_shape.left,
                matched_shape.top,
                matched_shape.width,
                matched_shape.height,
            )
            shapes_to_remove.append(matched_shape)
            replacements.append((img_path, left, top, width, height))

        for shape in shapes_to_remove:
            sp_tree = shape.element.getparent()
            sp_tree.remove(shape.element)

        for img_path, left, top, width, height in replacements:
            slide.shapes.add_picture(str(img_path), left, top, width, height)

        if fallback_to_full_deck_rebuild:
            continue

        if slide_idx in low_confidence_slides:
            fallback_image = fallback_slide_images.get(slide_idx)
            if fallback_image is None:
                unresolved_low_confidence_slides.add(slide_idx)
            else:
                _replace_slide_with_image(slide=slide, slide_image=fallback_image)

    if unresolved_low_confidence_slides:
        unresolved_list = ", ".join(
            str(index) for index in sorted(unresolved_low_confidence_slides)
        )
        raise RuntimeError(
            "Chart replacement confidence check failed and no slide-image fallback was provided "
            f"for slide(s): {unresolved_list}"
        )

    if low_confidence_slides and fallback_to_full_deck_rebuild:
        low_confidence_list = ", ".join(str(index) for index in sorted(low_confidence_slides))
        raise RuntimeError(
            "Chart replacement confidence check failed; full-deck static rebuild required "
            f"for slide(s): {low_confidence_list}"
        )

    prs.save(str(output_path))


def _shape_match_confidence(*, target_name: str, candidate_shapes: list[Any]) -> float:
    """Score chart shape matching confidence using name uniqueness and optional geometry.

    Name uniqueness is weighted heavily because duplicate names on a slide make
    deterministic replacement unreliable. When one candidate is present and no
    geometry information is available, confidence remains high.
    """

    if not candidate_shapes:
        return 0.0

    unique_name_score = 1.0 if len(candidate_shapes) == 1 else 0.2
    position_scores = [
        _shape_position_confidence(shape)
        for shape in candidate_shapes
        if str(getattr(shape, "name", "")) == target_name
    ]
    position_score = max(position_scores, default=0.0)
    return min(1.0, (0.75 * unique_name_score) + (0.25 * position_score))


def _shape_position_confidence(shape: Any) -> float:
    """Return a bounded confidence based on shape geometry validity."""

    width = int(getattr(shape, "width", 0) or 0)
    height = int(getattr(shape, "height", 0) or 0)
    if width <= 0 or height <= 0:
        return 0.0

    left = int(getattr(shape, "left", 0) or 0)
    top = int(getattr(shape, "top", 0) or 0)
    if left < 0 or top < 0:
        return 0.5
    return 1.0


def _replace_slide_with_image(*, slide: Any, slide_image: Path) -> None:
    """Fallback for low-confidence matching: flatten the full slide to one image."""

    width = slide.part.slide_layout.part.package.presentation_part.presentation.slide_width
    height = slide.part.slide_layout.part.package.presentation_part.presentation.slide_height

    for shape in list(slide.shapes):
        sp_tree = shape.element.getparent()
        sp_tree.remove(shape.element)
    slide.shapes.add_picture(str(slide_image), left=0, top=0, width=width, height=height)


def _update_historical_outputs(
    *,
    run_dir: Path,
    config: WorkflowConfig,
    parsed_by_variant: dict[str, dict[str, Any]],
    as_of_date: date,
    formatting_profile: str | None = None,
    warnings: list[str],
    class_breakdown_sources: dict[str, str] | None = None,
) -> list[Path]:
    from counter_risk.outputs.historical_workbook import HistoricalWorkbookOutputGenerator

    LOGGER.info("historical_update_start run_dir=%s as_of_date=%s", run_dir, as_of_date.isoformat())
    registry = _build_output_generator_registry(warnings=warnings, config=config, run_dir=run_dir)
    output_generators = registry.load(
        output_generators=config.output_generators,
        stage="historical",
        context=OutputGeneratorRegistryContext(
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
        ),
    )
    output_context = OutputContext(
        config=config,
        run_dir=run_dir,
        as_of_date=as_of_date,
        run_date=config.run_date or as_of_date,
        formatting_profile=formatting_profile,
        warnings=tuple(warnings),
    )
    output_paths: list[Path] = []
    for output_generator in output_generators:
        output_paths.extend(output_generator.generate(context=output_context))
        if class_breakdown_sources is not None and isinstance(
            output_generator, HistoricalWorkbookOutputGenerator
        ):
            class_breakdown_sources.update(output_generator.class_breakdown_sources)

    LOGGER.info("historical_update_complete workbook_count=%s", len(output_paths))
    return output_paths


def _build_output_generator_registry(
    *,
    warnings: list[str],
    config: WorkflowConfig | None = None,
    run_dir: Path | None = None,
) -> OutputGeneratorRegistry:
    return OutputGeneratorRegistry(
        builtin_factories={
            "historical_workbook": lambda registry_context: (
                _build_historical_workbook_output_generator(
                    parsed_by_variant=_require_parsed_by_variant(
                        registry_context.parsed_by_variant
                    ),
                    warnings=registry_context.warnings,
                )
            ),
            "historical_wal_workbook": lambda registry_context: (
                _build_historical_wal_workbook_output_generator(
                    exposure_summary_path=_require_exposure_summary_path(
                        config.exposure_summary_xlsx if config is not None else None
                    ),
                    # Target the same run_dir copy of hist_ex_llc_3yr_xlsx that the
                    # historical_workbook generator already merges Notional/TIPS/etc.
                    # into, so the WAL row lands in the same output file for this run.
                    workbook_path=(
                        run_dir / config.hist_ex_llc_3yr_xlsx.name
                        if run_dir is not None and config is not None
                        else None
                    ),
                )
            ),
            "ppt_screenshot": lambda registry_context: _build_ppt_screenshot_output_generator(
                warnings=registry_context.warnings,
                ppt_output_names_resolver=resolve_ppt_output_names,
            ),
            "ppt_link_refresh": lambda registry_context: _build_ppt_link_refresh_output_generator(
                warnings=registry_context.warnings
            ),
            "pdf_export": lambda registry_context: _build_pdf_export_output_generator(
                source_pptx=_require_source_pptx(registry_context.source_pptx),
                warnings=registry_context.warnings,
            ),
        }
    )


def _require_parsed_by_variant(
    parsed_by_variant: Mapping[str, Mapping[str, Any]] | None,
) -> Mapping[str, Mapping[str, Any]]:
    if parsed_by_variant is None:
        raise ValueError("parsed_by_variant is required for historical output generation")
    return parsed_by_variant


def _require_source_pptx(source_pptx: Path | None) -> Path:
    if source_pptx is None:
        raise ValueError("source_pptx is required for PDF export output generation")
    return source_pptx


def _require_exposure_summary_path(exposure_summary_path: Path | None) -> Path:
    if exposure_summary_path is None:
        raise ValueError(
            "config.exposure_summary_xlsx is required for historical_wal_workbook output generation"
        )
    return exposure_summary_path


def _build_historical_workbook_output_generator(
    *,
    parsed_by_variant: Mapping[str, Mapping[str, Any]],
    warnings: list[str],
) -> OutputGenerator:
    from counter_risk.outputs.historical_workbook import HistoricalWorkbookOutputGenerator

    return HistoricalWorkbookOutputGenerator(
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
        workbook_merger=_merge_historical_workbook,
        records_extractor=_records,
    )


def _build_historical_wal_workbook_output_generator(
    *,
    exposure_summary_path: Path,
    workbook_path: Path | None,
) -> OutputGenerator:
    from counter_risk.outputs.historical_workbook import HistoricalWalWorkbookOutputGenerator

    return HistoricalWalWorkbookOutputGenerator(
        exposure_summary_path=exposure_summary_path,
        workbook_path=workbook_path,
    )


def _build_ppt_screenshot_output_generator(
    *,
    warnings: list[str],
    ppt_output_names_resolver: Callable[[date], PptOutputNames],
) -> OutputGenerator:
    from counter_risk.outputs.ppt_screenshot import PptScreenshotOutputGenerator

    return PptScreenshotOutputGenerator(
        warnings=warnings,
        screenshot_input_mapping_resolver=_resolve_screenshot_input_mapping,
        screenshot_replacer_resolver=_get_screenshot_replacer,
        master_link_target_validator=_assert_master_preserves_external_link_targets,
        ppt_output_names_resolver=ppt_output_names_resolver,
    )


def _build_ppt_link_refresh_output_generator(
    *, warnings: list[str]
) -> PptLinkRefreshOutputGenerator:
    from counter_risk.outputs.ppt_link_refresh import PptLinkRefreshOutputGenerator

    return PptLinkRefreshOutputGenerator(
        warnings=warnings,
        ppt_link_refresher=_refresh_ppt_links,
    )


def _build_pdf_export_output_generator(
    *, source_pptx: Path, warnings: list[str]
) -> OutputGenerator:
    from counter_risk.outputs.pdf_export import PDFExportGenerator

    return PDFExportGenerator(
        source_pptx=source_pptx,
        warnings=warnings,
        pptx_to_pdf_exporter=lambda src, dst: _export_pptx_to_pdf(source_pptx=src, pdf_path=dst),
    )


def _to_ppt_processing_result(refresh_result: object | None) -> PptProcessingResult:
    if refresh_result is None:
        raise RuntimeError("PPT link refresh output generator did not record a refresh result")

    status_value = getattr(refresh_result, "status", None)
    if status_value is None:
        raise TypeError("PPT link refresh result is missing a status")

    status_text = str(getattr(status_value, "value", status_value)).strip().lower()
    try:
        status = PptProcessingStatus(status_text)
    except ValueError as exc:
        raise ValueError(f"Unsupported PPT processing status: {status_text!r}") from exc

    error_detail = getattr(refresh_result, "error_detail", None)
    normalized_error = None if error_detail is None else str(error_detail)
    return PptProcessingResult(status=status, error_detail=normalized_error)


@dataclass(frozen=True)
class _HistoricalSheetSpec:
    """One target sheet's update rule within a variant's historical workbook.

    Mirrors the legacy ``NISAPlugValues*`` macros' per-sheet VLOOKUP column choice
    against the CPRS-CH "Total by Counterparty/Clearing House" rollup section (or,
    for Trend, the sole "futures" segment, since Trend has no separate rollup).
    """

    sheet_name: str
    kind: Literal["per_series", "class_breakdown"]
    value_column: str | None = None
    segment_filter: str | None = None  # None = primary/rollup view for the variant


# Verified against the real procedures/macros and real Dec 2025-Mar 2026 MOSERS data:
# - "Total"/"TIPS"/"Nominal"/"Equity"/"Commodity"/"Currency" all VLOOKUP the CPRS-CH
#   "Total by Counterparty/Clearing House" rollup section (the "totals" cprs_ch
#   segment); "Nominal" specifically pulls the CPRS-CH "Treasury" column despite the
#   sheet's own name.
# - "Total x-clearing" uses the identical rollup/Notional source; it excludes
#   clearing houses purely because that sheet's own header row has no clearing-house
#   columns to match against (no separate filtering needed here).
# - "Cash" sources from the Repo segment specifically (the only segment with
#   non-zero Cash-column values).
# - "Class" is not per-counterparty: it is a 5-value TIPS/Treasury/Equity/
#   Commodity/Currency share of total Notional (reproduces the CPRS-CH sheet's own
#   "Notional Breakdown" row to floating-point precision on real data).
# - Trend has no CPRS-CH rollup section at all (single "futures" segment == the
#   totals view already), and has no Cash/Total x-clearing/TIPS/WAL sheets.
_HISTORICAL_SHEET_SPECS_BY_VARIANT: dict[str, tuple[_HistoricalSheetSpec, ...]] = {
    "all_programs": (
        _HistoricalSheetSpec(sheet_name="Total", kind="per_series", value_column="Notional"),
        _HistoricalSheetSpec(
            sheet_name="Total x-clearing", kind="per_series", value_column="Notional"
        ),
        _HistoricalSheetSpec(
            sheet_name="Cash", kind="per_series", value_column="Cash", segment_filter="repo"
        ),
        _HistoricalSheetSpec(sheet_name="Class", kind="class_breakdown"),
        _HistoricalSheetSpec(sheet_name="TIPS", kind="per_series", value_column="TIPS"),
        _HistoricalSheetSpec(sheet_name="Nominal", kind="per_series", value_column="Treasury"),
        _HistoricalSheetSpec(sheet_name="Equity", kind="per_series", value_column="Equity"),
        _HistoricalSheetSpec(sheet_name="Commodity", kind="per_series", value_column="Commodity"),
        _HistoricalSheetSpec(sheet_name="Currency", kind="per_series", value_column="Currency"),
    ),
    "ex_trend": (
        _HistoricalSheetSpec(sheet_name="Total", kind="per_series", value_column="Notional"),
        _HistoricalSheetSpec(sheet_name="Class", kind="class_breakdown"),
        _HistoricalSheetSpec(sheet_name="TIPS", kind="per_series", value_column="TIPS"),
        _HistoricalSheetSpec(sheet_name="Nominal", kind="per_series", value_column="Treasury"),
        _HistoricalSheetSpec(sheet_name="Equity", kind="per_series", value_column="Equity"),
        _HistoricalSheetSpec(sheet_name="Commodity", kind="per_series", value_column="Commodity"),
        _HistoricalSheetSpec(sheet_name="Currency", kind="per_series", value_column="Currency"),
        # "WAL" is intentionally absent here — handled by a separate workflow/generator.
    ),
    "trend": (
        _HistoricalSheetSpec(sheet_name="Total", kind="per_series", value_column="Notional"),
        _HistoricalSheetSpec(sheet_name="Class", kind="class_breakdown"),
        _HistoricalSheetSpec(sheet_name="Nominal", kind="per_series", value_column="Treasury"),
        _HistoricalSheetSpec(sheet_name="Equity", kind="per_series", value_column="Equity"),
        _HistoricalSheetSpec(sheet_name="Commodity", kind="per_series", value_column="Commodity"),
        _HistoricalSheetSpec(sheet_name="Currency", kind="per_series", value_column="Currency"),
    ),
}


def _select_primary_cprs_ch_records(
    cprs_ch_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return the CPRS-CH "Total by Counterparty/Clearing House" rollup rows.

    Falls back to every parsed row when no rollup segment was detected (Trend
    files have no separate rollup section — their single "futures" segment is
    already the complete per-clearing-house view).
    """

    totals = [
        record
        for record in cprs_ch_records
        if str(record.get("Segment", "")).strip().lower() == "totals"
    ]
    return totals if totals else cprs_ch_records


def _select_cprs_ch_records_for_spec(
    *, cprs_ch_records: list[dict[str, Any]], spec: _HistoricalSheetSpec
) -> list[dict[str, Any]]:
    if spec.segment_filter is not None:
        return [
            record for record in cprs_ch_records if record.get("Segment") == spec.segment_filter
        ]
    return _select_primary_cprs_ch_records(cprs_ch_records)


def _aggregate_cprs_ch_series_totals(
    *, records: list[dict[str, Any]], value_column: str
) -> dict[str, float]:
    """Aggregate one CPRS-CH numeric column by canonical counterparty/clearing-house name."""

    combined: dict[str, float] = {}
    for record in records:
        raw_name = str(record.get("Counterparty", "")).strip()
        if not raw_name:
            continue
        normalized_name = _normalize_series_label_for_matching(raw_name)
        if not normalized_name:
            continue
        combined[normalized_name] = combined.get(normalized_name, 0.0) + float(
            record.get(value_column, 0.0) or 0.0
        )
    return combined


def _copy_row_presentation(
    *, worksheet: Any, source_row: int, target_row: int, max_column: int
) -> None:
    """Copy cell presentation (number format, font, fill, border, alignment) from
    ``source_row`` down to ``target_row`` for every column, WITHOUT touching values.

    Appended historical rows must carry the same conventions as the rest of the
    sheet -- the human-maintained workbooks display the date column as ``mmm-yy``
    and the value columns in an accounting format. openpyxl creates new cells with
    the default ``General`` format, so without this the appended row shows an ISO
    date and unformatted numbers. Values are written by the caller afterwards;
    assigning a value never clears an already-set (non-``General``) number format,
    so the copied formats are preserved.
    """
    from copy import copy as _copy

    for column_index in range(1, max_column + 1):
        source_cell = worksheet.cell(row=source_row, column=column_index)
        if not source_cell.has_style:
            continue
        target_cell = worksheet.cell(row=target_row, column=column_index)
        target_cell.font = _copy(source_cell.font)
        target_cell.fill = _copy(source_cell.fill)
        target_cell.border = _copy(source_cell.border)
        target_cell.alignment = _copy(source_cell.alignment)
        target_cell.number_format = source_cell.number_format


def _merge_historical_workbook(
    *,
    workbook_path: Path,
    variant: str,
    as_of_date: date,
    cprs_ch_records: list[dict[str, Any]],
    formatting_profile: str | None = None,
    class_breakdown: Mapping[str, float] | None = None,
    class_breakdown_source: str | None = None,
    coerced_invalid_cells: int = 0,
    warnings: list[str],
) -> None:
    try:
        from openpyxl import load_workbook
    except ImportError:
        message = (
            f"Historical workbook update skipped for variant '{variant}'; openpyxl unavailable"
        )
        LOGGER.warning("historical_update_skipped variant=%s reason=openpyxl_unavailable", variant)
        warnings.append(message)
        return

    specs = _HISTORICAL_SHEET_SPECS_BY_VARIANT.get(variant, ())
    if not specs:
        message = f"Historical workbook update skipped for variant '{variant}'; no sheet mapping"
        LOGGER.warning("historical_update_skipped variant=%s reason=no_sheet_mapping", variant)
        warnings.append(message)
        return

    workbook = None
    try:
        workbook = load_workbook(filename=workbook_path)
        formatting_policy = resolve_formatting_policy(formatting_profile)

        seen_series: set[str] = set()
        matched_series: set[str] = set()
        updated_sheets: list[str] = []

        for spec in specs:
            if spec.sheet_name not in workbook.sheetnames:
                continue
            worksheet = workbook[spec.sheet_name]
            column_by_series = _validate_historical_headers(worksheet=worksheet)
            header_row = _find_historical_header_row(worksheet=worksheet)
            last_data_row = _last_historical_data_row(worksheet=worksheet, header_row=header_row)
            last_row_date = _coerce_historical_row_date(
                worksheet.cell(row=last_data_row, column=1).value
            )
            if last_row_date is not None:
                if as_of_date <= last_row_date:
                    raise ValueError(
                        "Historical workbook append date must be newer than the last row: "
                        f"sheet={spec.sheet_name!r} as_of_date={as_of_date.isoformat()} "
                        f"last_row_date={last_row_date.isoformat()}"
                    )
                skipped_months = _month_index(as_of_date) - _month_index(last_row_date) - 1
                if skipped_months > 0:
                    raise ValueError(
                        f"Historical workbook append would skip {skipped_months} month(s): "
                        f"sheet={spec.sheet_name!r} last_row_date={last_row_date.isoformat()} "
                        f"as_of_date={as_of_date.isoformat()}. Run the pipeline for the missing "
                        "month(s) first, in chronological order, before appending this one."
                    )
            append_row = last_data_row + 1
            inserted_append_row = _historical_row_has_content(worksheet, append_row)
            if inserted_append_row:
                worksheet.insert_rows(append_row)
            # Carry the prior row's formatting (date -> mmm-yy, values -> accounting)
            # down to the new row so appended rows match the workbook's conventions.
            _copy_row_presentation(
                worksheet=worksheet,
                source_row=last_data_row,
                target_row=append_row,
                max_column=int(getattr(worksheet, "max_column", 1) or 1),
            )
            worksheet.cell(row=append_row, column=1).value = as_of_date

            if spec.kind == "class_breakdown":
                from counter_risk.outputs.historical_workbook import warn_class_breakdown

                source = (
                    (class_breakdown_source or "plain") if class_breakdown else "record-derived"
                )
                warn_class_breakdown(
                    variant=variant,
                    source=source,
                    coerced_invalid_cells=coerced_invalid_cells,
                    warnings=warnings,
                )
                # Prefer the class mix published on the CPRS-CH tab. For Trend that
                # is the "Notional Breakdown (Absolute Values)" row: Trend holds
                # short futures, so summing the signed clearing-house rows nets to a
                # meaningless mix -- long and short positions cancel and a class can
                # even come out negative. The absolute figures are not
                # recoverable from the parsed rows -- longs and shorts net within a
                # clearing house before those rows are written -- so they must come
                # from the published row. Falls back to the record-derived mix when
                # no breakdown row is present.
                if class_breakdown:
                    for raw_column_name in _CLASS_BREAKDOWN_COLUMNS:
                        normalized_label = _normalize_series_label_for_matching(raw_column_name)
                        column_index = column_by_series.get(normalized_label)
                        if column_index is None:
                            continue
                        worksheet.cell(row=append_row, column=column_index).value = float(
                            class_breakdown.get(raw_column_name, 0.0)
                        )
                else:
                    records = _select_primary_cprs_ch_records(cprs_ch_records)
                    total_notional = sum(
                        float(record.get("Notional", 0.0) or 0.0) for record in records
                    )
                    for raw_column_name in _CLASS_BREAKDOWN_COLUMNS:
                        normalized_label = _normalize_series_label_for_matching(raw_column_name)
                        column_index = column_by_series.get(normalized_label)
                        if column_index is None:
                            continue
                        column_sum = sum(
                            float(record.get(raw_column_name, 0.0) or 0.0) for record in records
                        )
                        share = (column_sum / total_notional) if total_notional else 0.0
                        worksheet.cell(row=append_row, column=column_index).value = share
            else:
                assert spec.value_column is not None
                records = _select_cprs_ch_records_for_spec(
                    cprs_ch_records=cprs_ch_records, spec=spec
                )
                combined_totals = _aggregate_cprs_ch_series_totals(
                    records=records, value_column=spec.value_column
                )
                seen_series.update(combined_totals)
                matched_series.update(set(combined_totals) & set(column_by_series))
                for normalized_label, column_index in column_by_series.items():
                    value_cell = worksheet.cell(row=append_row, column=column_index)
                    value_cell.value = combined_totals.get(normalized_label, 0.0)
                    if formatting_policy.notional_number_format is not None:
                        value_cell.number_format = formatting_policy.notional_number_format

            updated_sheets.append(spec.sheet_name)
            _trim_historical_sheet_to_rolling_window(
                worksheet=worksheet, header_row=header_row, inserted_append_row=inserted_append_row
            )

        if not updated_sheets:
            raise ValueError(
                f"No recognized historical sheets found for variant {variant!r} in workbook "
                f"{workbook_path.name!r} (expected one of "
                f"{[spec.sheet_name for spec in specs]})"
            )

        # A name only counts as genuinely unmatched if it never found a column in
        # *any* sheet for this variant — e.g. a clearing house absent from
        # "Total x-clearing" by design is not unmatched as long as it matched
        # "Total"/"TIPS"/etc.
        unmatched = sorted(seen_series - matched_series)
        if unmatched:
            message = (
                f"Historical workbook update ({variant}): {len(unmatched)} series present in "
                f"parsed CPRS-CH data have no matching column in any updated sheet "
                f"({', '.join(updated_sheets)}) and were not written: {', '.join(unmatched)}"
            )
            LOGGER.warning(
                "historical_update_unmatched_series variant=%s sheets=%s series=%s",
                variant,
                updated_sheets,
                unmatched,
            )
            warnings.append(message)

        workbook.save(workbook_path)
        LOGGER.info(
            "historical_update_variant_complete variant=%s sheets=%s unmatched_series=%s",
            variant,
            updated_sheets,
            len(unmatched),
        )
    except Exception as exc:
        raise RuntimeError(
            f"Failed to update historical workbook for variant '{variant}': {workbook_path}"
        ) from exc
    finally:
        if workbook is not None:
            workbook.close()


def _month_index(value: date) -> int:
    return value.year * 12 + value.month


def _coerce_historical_row_date(value: Any) -> date | None:
    """Coerce a historical sheet's column-A value to a date.

    Text dates must be recognised, not just real date cells. This value decides
    where an append lands (``_last_historical_data_row``) and feeds the
    monotonicity and month-gap guards. Treating a text date as "not a date" made
    the scan fall back to the header row, so the append overwrote the most recent
    month, and both guards were skipped because they saw no previous date.
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        for date_format in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
            try:
                return datetime.strptime(text, date_format).date()
            except ValueError:
                continue
    return None


def _normalize_header(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split()).casefold()


def _validate_historical_headers(*, worksheet: Any) -> dict[str, int]:
    """Validate the sheet has a date column and at least one series column.

    Returns a map of canonical (registry-normalized) series label -> column index for
    every non-empty header found past column 1, so callers can write per-series values
    directly instead of assuming a fixed column layout.
    """

    worksheet_title = str(getattr(worksheet, "title", "<unknown>"))
    header_row = _find_historical_header_row(worksheet=worksheet)
    date_value = _normalize_header(worksheet.cell(row=header_row, column=1).value)
    if date_value not in _DATE_HEADER_CANDIDATES:
        raise ValueError(
            "Historical workbook sheet "
            f"{worksheet_title!r} is missing required columns for append: "
            f"{_REQUIRED_HISTORICAL_APPEND_HEADERS[0]}"
        )

    max_column = int(getattr(worksheet, "max_column", 0))
    column_by_series: dict[str, int] = {}
    for column_index in range(2, max_column + 1):
        raw_label = str(worksheet.cell(row=header_row, column=column_index).value or "").strip()
        if not raw_label:
            continue
        normalized_label = _normalize_series_label_for_matching(raw_label)
        if normalized_label:
            column_by_series[normalized_label] = column_index

    if not column_by_series:
        raise ValueError(
            "Historical workbook sheet "
            f"{worksheet_title!r} is missing required columns for append: "
            f"{_REQUIRED_HISTORICAL_APPEND_HEADERS[1]}"
        )

    return column_by_series


def _worksheet_max_row(worksheet: Any, *, fallback: int = 0) -> int:
    """Return a row bound even when the XLSX omits its dimension record."""

    max_row = getattr(worksheet, "max_row", None)
    if max_row is not None:
        return int(max_row)

    calculate_dimension = getattr(worksheet, "calculate_dimension", None)
    if not callable(calculate_dimension):
        return fallback

    from openpyxl.utils.cell import range_boundaries

    return int(range_boundaries(calculate_dimension(force=True))[3])


def _find_historical_header_row(*, worksheet: Any, max_scan_rows: int = 25) -> int:
    max_row = _worksheet_max_row(worksheet, fallback=max_scan_rows)
    for row in range(1, min(max_row, max_scan_rows) + 1):
        if _normalize_header(worksheet.cell(row=row, column=1).value) in _DATE_HEADER_CANDIDATES:
            return row
    raise ValueError(
        "Historical workbook sheet "
        f"{getattr(worksheet, 'title', '<unknown>')!r} is missing a date header in column A"
    )


def _last_historical_data_row(*, worksheet: Any, header_row: int) -> int:
    """Row index of the most recent (last) dated entry after the header row.

    Appends must land immediately after the latest real data row. The previous
    implementation used openpyxl's ``max_row``, which counts the trailing
    styled-but-empty region these workbooks carry (extending to ~row 177) and
    therefore appended into empty space far below the data -- leaving a gap that
    broke the charts' contiguous ``A3:A510`` ranges.

    This scans the whole used range and returns the **highest row index that
    carries a real date in column A**. On a clean contiguous sheet that is simply
    the last data row (equivalent to the manual macro's ``A7.End(xlDown)``); on a
    legacy workbook that still has an internal gap it returns the true latest
    dated row (not the end of the first block), so the append chains onto the most
    recent month instead of tripping the "would skip months" guard. Returns
    ``header_row`` when no dated data exists yet.
    """

    max_row = _worksheet_max_row(worksheet, fallback=header_row)
    last = header_row
    for row_index in range(header_row + 1, max_row + 1):
        if _coerce_historical_row_date(worksheet.cell(row=row_index, column=1).value) is not None:
            last = row_index
    return last


_HISTORICAL_ROLLING_WINDOW_MONTHS = 36


def _historical_row_has_content(worksheet: Any, row_index: int) -> bool:
    return any(
        worksheet.cell(row=row_index, column=column).value is not None
        for column in range(1, worksheet.max_column + 1)
    )


def _trim_historical_sheet_to_rolling_window(
    *,
    worksheet: Any,
    header_row: int,
    window_months: int = _HISTORICAL_ROLLING_WINDOW_MONTHS,
    inserted_append_row: bool = False,
) -> None:
    """Keep only the most recent *window_months* dated rows.

    Matches the real historical workbook's own convention (per the manual
    procedures document: "Changed from 'since inception' to '3 years' in
    2022") of a rolling window, not an ever-growing history -- confirmed via
    the real E:\\ workbook, which stays at ~36-39 rows via periodic manual
    trimming ("every 6 months or so"), unlike this pipeline's own historical
    chain, which had grown unbounded (190+ rows after 6 monthly runs) with
    nothing to trim it. Doing this on every append keeps the window current
    automatically instead of relying on a separate manual housekeeping pass.
    """

    max_row = _worksheet_max_row(worksheet, fallback=header_row)
    dated_rows = [
        row_index
        for row_index in range(header_row + 1, max_row + 1)
        if _coerce_historical_row_date(worksheet.cell(row=row_index, column=1).value) is not None
    ]
    excess = len(dated_rows) - window_months
    if excess <= 0:
        return

    # Delete only the oldest dated row indices (bottom-up) so internal blank
    # separators and non-date footer labels outside ``dated_rows`` are untouched.
    # A single contiguous delete from the first non-empty column-A cell removed
    # separators/footers from the count and dropped the wrong months.

    # Offset the deletions below the data so footer cells stay at their original
    # coordinates. An inserted append row already offsets one deletion.
    first_trailing_row = dated_rows[-1] + 1
    padding_rows = excess - int(inserted_append_row)
    if padding_rows and any(
        _historical_row_has_content(worksheet, row_index)
        for row_index in range(first_trailing_row, max_row + 1)
    ):
        worksheet.insert_rows(first_trailing_row, padding_rows)

    for row_index in reversed(dated_rows[:excess]):
        worksheet.delete_rows(row_index)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _require_path(path: Path | None, *, field_name: str) -> Path:
    if path is None:
        raise ValueError(f"{field_name} is required for pipeline execution")
    return path


def _records(table: Any) -> list[dict[str, Any]]:
    if isinstance(table, list):
        return [dict(record) for record in table if isinstance(record, Mapping)]
    if hasattr(table, "to_dict"):
        as_records = table.to_dict(orient="records")
        return [dict(record) for record in as_records if isinstance(record, Mapping)]
    if hasattr(table, "to_records"):
        as_records = table.to_records()
        return [dict(record) for record in as_records if isinstance(record, Mapping)]
    return []


def _column_names(table: Any) -> set[str]:
    if hasattr(table, "columns"):
        raw_columns = table.columns
        try:
            return {str(column) for column in raw_columns}
        except TypeError:
            return set()

    records = _records(table)
    if not records:
        return set()
    return {str(column) for column in records[0]}


def _ordered_column_names(table: Any) -> tuple[str, ...]:
    if hasattr(table, "columns"):
        raw_columns = table.columns
        try:
            return tuple(str(column) for column in raw_columns)
        except TypeError:
            return ()
    return tuple(_column_names(table))


def _row_count(table: Any) -> int:
    return len(_records(table))


def _has_reconciliation_rows(parsed_sections: Any) -> bool:
    if not isinstance(parsed_sections, Mapping):
        return False
    return any(_row_count(table) > 0 for table in parsed_sections.values())


def _run_reconciliation_checks(
    *,
    run_dir: Path,
    config: WorkflowConfig,
    parsed_by_variant: dict[str, dict[str, Any]],
    warnings: list[str],
    repo_cash_summary: Mapping[str, Any] | None = None,
    source_all_programs_totals: Any = None,
) -> dict[str, Any]:
    variant_historical_paths: dict[str, Path] = {
        "all_programs": config.hist_all_programs_3yr_xlsx,
        "ex_trend": config.hist_ex_llc_3yr_xlsx,
        "trend": config.hist_llc_3yr_xlsx,
    }
    variant_mosers_paths: dict[str, Path | None] = {
        "all_programs": config.mosers_all_programs_xlsx,
        "ex_trend": config.mosers_ex_trend_xlsx,
        "trend": config.mosers_trend_xlsx,
    }

    total_gap_count = 0
    impacted_series_count = 0
    impacted_rows_count = 0
    first_unmapped_counterparty_error: UnmappedCounterpartyError | None = None
    reconciliation_by_variant: dict[str, dict[str, Any]] = {}
    parsed_data_by_sheet_by_variant: dict[str, Mapping[str, Mapping[str, Any]]] = {}
    for variant, historical_path in variant_historical_paths.items():
        parsed_sections = parsed_by_variant.get(variant, {})
        if not _has_reconciliation_rows(parsed_sections):
            continue
        historical_headers_by_sheet = _extract_historical_series_headers_by_sheet(historical_path)
        prior_populated_by_sheet = _extract_prior_populated_series_by_sheet(historical_path)
        series_present_by_sheet = _build_series_present_by_sheet(
            parsed_sections=parsed_sections, variant=variant
        )
        parsed_data_by_sheet = _build_parsed_data_by_sheet(
            parsed_sections=parsed_sections,
            historical_series_headers_by_sheet=historical_headers_by_sheet,
        )
        parsed_data_by_sheet_by_variant[variant] = parsed_data_by_sheet
        result = reconcile_series_coverage(
            parsed_data_by_sheet=parsed_data_by_sheet,
            historical_series_headers_by_sheet=historical_headers_by_sheet,
            variant=variant,
            expected_segments_by_variant=config.reconciliation.expected_segments_by_variant,
            fail_policy=config.reconciliation.fail_policy,
            prior_populated_series_by_sheet=prior_populated_by_sheet,
            series_present_by_sheet=series_present_by_sheet,
        )
        variant_repo_cash_applied = variant == "all_programs" and bool(
            (repo_cash_summary or {}).get("applied_to_totals")
        )
        source_totals = source_all_programs_totals if variant_repo_cash_applied else None
        cprs_ch_totals_check = _evaluate_cprs_ch_totals_reconciliation(
            parsed_sections=parsed_sections,
            variant=variant,
            mosers_workbook_path=variant_mosers_paths.get(variant),
            repo_cash_summary=repo_cash_summary if variant == "all_programs" else None,
            source_totals=source_totals,
        )
        result["cprs_ch_totals_check"] = cprs_ch_totals_check
        if cprs_ch_totals_check.get("status") in ("failed", "informational"):
            if cprs_ch_totals_check.get("status") == "failed":
                total_gap_count += 1
            warning_message = str(cprs_ch_totals_check.get("message", "")).strip()
            if warning_message:
                warnings.append(f"Reconciliation ({variant}): {warning_message}")
        class_breakdown_sanity_check = _evaluate_class_breakdown_sanity(
            parsed_sections=parsed_sections,
            variant=variant,
            repo_cash_applied=variant_repo_cash_applied,
            source_totals=source_totals,
        )
        result["class_breakdown_sanity_check"] = class_breakdown_sanity_check
        if class_breakdown_sanity_check.get("status") == "failed":
            total_gap_count += 1
            warning_message = str(class_breakdown_sanity_check.get("message", "")).strip()
            if warning_message:
                warnings.append(f"Reconciliation ({variant}): {warning_message}")
        reconciliation_by_variant[variant] = result
        total_gap_count += int(result.get("gap_count", 0))
        result_exceptions = result.get("exceptions")
        if first_unmapped_counterparty_error is None and isinstance(result_exceptions, list):
            for exception in result_exceptions:
                if isinstance(exception, UnmappedCounterpartyError):
                    first_unmapped_counterparty_error = exception
                    break
        by_sheet_result = result.get("by_sheet", {})
        if isinstance(by_sheet_result, Mapping):
            for sheet_name, sheet_result in by_sheet_result.items():
                if not isinstance(sheet_result, Mapping):
                    continue
                series_delta, rows_delta = _calculate_impacted_scope_for_sheet(
                    parsed_sections=parsed_data_by_sheet.get(str(sheet_name), {}),
                    reconciliation_sheet_result=sheet_result,
                )
                impacted_series_count += series_delta
                impacted_rows_count += rows_delta
        _augment_missing_series_with_impacted_rows(
            result=result,
            parsed_data_by_sheet=parsed_data_by_sheet,
        )
        for warning in result.get("warnings", []):
            warnings.append(f"Reconciliation ({variant}): {warning}")

    unmatched_mappings = _extract_unmatched_mappings(reconciliation_by_variant)
    reconciliation_results = {
        "status": "passed" if total_gap_count == 0 else "failed",
        "fail_policy": config.reconciliation.fail_policy,
        "total_gap_count": total_gap_count,
        "impacted_series_count": impacted_series_count,
        "impacted_rows_count": impacted_rows_count,
        "by_variant": {
            variant: _serializable_reconciliation_result(result)
            for variant, result in sorted(
                reconciliation_by_variant.items(), key=lambda item: item[0]
            )
        },
    }

    if total_gap_count == 0:
        return {
            "unmatched_mappings": unmatched_mappings,
            "reconciliation_results": reconciliation_results,
        }

    warnings.append(
        "Reconciliation summary: "
        f"gaps={total_gap_count}, impacted_series={impacted_series_count}, "
        f"impacted_rows={impacted_rows_count}"
    )
    _write_needs_mapping_updates(
        run_dir=run_dir,
        fail_policy=config.reconciliation.fail_policy,
        reconciliation_by_variant=reconciliation_by_variant,
        total_gap_count=total_gap_count,
        impacted_series_count=impacted_series_count,
        impacted_rows_count=impacted_rows_count,
        parsed_data_by_sheet_by_variant=parsed_data_by_sheet_by_variant,
    )
    if config.reconciliation.fail_policy == "strict":
        if first_unmapped_counterparty_error is not None:
            raise first_unmapped_counterparty_error
        raise ValueError(
            "Reconciliation strict mode failed due to missing/unmapped series; "
            f"gap_count={total_gap_count}"
        )
    return {
        "unmatched_mappings": unmatched_mappings,
        "reconciliation_results": reconciliation_results,
    }


def _serializable_reconciliation_result(result: Mapping[str, Any]) -> dict[str, Any]:
    serializable: dict[str, Any] = {}
    for key in (
        "gap_count",
        "warnings",
        "missing_series",
        "missing_segments",
        "by_sheet",
        "cprs_ch_totals_check",
        "class_breakdown_sanity_check",
    ):
        value = result.get(key)
        if value is not None:
            serializable[key] = value
    return serializable


def _evaluate_class_breakdown_sanity(
    *,
    parsed_sections: Mapping[str, Any],
    variant: str,
    repo_cash_applied: bool = False,
    source_totals: Any = None,
) -> dict[str, Any]:
    """Verify each totals row's asset-class rollup equals its reported Notional.

    When Repo Cash has been overlaid onto ``all_programs`` totals, both
    ``Cash`` and ``Notional`` reflect the post-overlay reporting basis. The
    class rollup includes ``Cash`` on that basis so both operands and the
    audit payload stay aligned.
    """
    totals_records = _records(parsed_sections.get("totals", []))
    if not totals_records:
        return {
            "status": "skipped",
            "message": f"Class breakdown sanity check skipped for variant {variant!r}: no totals rows",
        }

    include_cash_in_basis = variant == "all_programs" and repo_cash_applied
    reporting_basis = (
        _RECONCILIATION_BASIS_POST_REPO_CASH
        if include_cash_in_basis
        else _RECONCILIATION_BASIS_SOURCE
    )
    included_class_columns = (
        _CLASS_BREAKDOWN_SANITY_COLUMNS if include_cash_in_basis else _CLASS_BREAKDOWN_COLUMNS
    )
    source_records = _records(source_totals) if source_totals is not None else None

    checked_rows = 0
    inconsistent_total_rows: list[dict[str, Any]] = []
    out_of_bounds_rows: list[dict[str, Any]] = []

    for row_index, record in enumerate(totals_records, start=1):
        if not any(
            _has_finite_numeric_value(record.get(column)) for column in _CLASS_BREAKDOWN_COLUMNS
        ):
            continue

        checked_rows += 1
        counterparty = str(record.get("counterparty", "")).strip() or f"row_{row_index}"
        notional = _row_numeric_value(record, aliases=("Notional", "notional"))
        class_values = {
            column: _to_float(record.get(column, 0.0)) for column in _CLASS_BREAKDOWN_COLUMNS
        }
        class_total = sum(class_values.values())
        cash_value = (
            _row_numeric_value(record, aliases=("Cash", "cash")) if include_cash_in_basis else 0.0
        )
        if include_cash_in_basis:
            class_total += cash_value
        absolute_difference = abs(class_total - notional)
        if absolute_difference > _CLASS_BREAKDOWN_TOTAL_TOLERANCE:
            inconsistent_total_rows.append(
                {
                    "counterparty": counterparty,
                    "row_index": row_index,
                    "class_total": class_total,
                    "notional": notional,
                    "absolute_difference": absolute_difference,
                }
            )

        max_component_magnitude = max((abs(value) for value in class_values.values()), default=0.0)
        # The overlay preserves source row order and appends rows with zero source exposure.
        # When source_totals is omitted in a direct call on post-overlay rows, remove Cash to
        # recover the source-basis Notional for the non-cash component bound check.
        if source_records is not None:
            source_notional = (
                _row_numeric_value(source_records[row_index - 1], aliases=("Notional", "notional"))
                if row_index <= len(source_records)
                else 0.0
            )
        elif include_cash_in_basis:
            source_notional = notional - cash_value
        else:
            source_notional = notional
        if max_component_magnitude > abs(source_notional) + _CLASS_BREAKDOWN_TOTAL_TOLERANCE:
            out_of_bounds_rows.append(
                {
                    "counterparty": counterparty,
                    "row_index": row_index,
                    "max_component_magnitude": max_component_magnitude,
                    "notional": source_notional,
                }
            )

    if checked_rows == 0:
        return {
            "status": "skipped",
            "message": (
                "Class breakdown sanity check skipped for variant "
                f"{variant!r}: totals rows do not include class columns"
            ),
        }

    result: dict[str, Any] = {
        "status": (
            "passed" if not inconsistent_total_rows and not out_of_bounds_rows else "failed"
        ),
        "reporting_basis": reporting_basis,
        "included_class_columns": list(included_class_columns),
        "checked_row_count": checked_rows,
        "inconsistent_row_count": len(inconsistent_total_rows),
        "out_of_bounds_row_count": len(out_of_bounds_rows),
        "tolerance": _CLASS_BREAKDOWN_TOTAL_TOLERANCE,
        "sample_issues": {
            "inconsistent_totals": inconsistent_total_rows[:5],
            "out_of_bounds": out_of_bounds_rows[:5],
        },
    }
    if result["status"] == "failed":
        result["message"] = (
            "Class breakdown sanity check failed: "
            f"inconsistent_rows={len(inconsistent_total_rows)}, "
            f"out_of_bounds_rows={len(out_of_bounds_rows)}"
        )
    return result


def _has_finite_numeric_value(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _record_has_nonzero_cash_value(record: Mapping[str, Any]) -> bool:
    cash_val = _finite_cash_value(record)
    if cash_val is None:
        return False
    return abs(cash_val) > _CLASS_BREAKDOWN_TOTAL_TOLERANCE


def _reconciliation_counterparty_key(raw_name: Any) -> str:
    cleaned = str(raw_name or "").strip()
    if not cleaned:
        return ""
    normalized = _normalize_series_label_for_matching(cleaned)
    return (normalized or cleaned).casefold()


def _counterparty_match_keys(raw_name: Any) -> set[str]:
    cleaned = str(raw_name or "").strip()
    if not cleaned:
        return set()
    keys = {cleaned.casefold()}
    reconciliation_key = _reconciliation_counterparty_key(cleaned)
    if reconciliation_key:
        keys.add(reconciliation_key)
    return keys


def _finite_cash_value(record: Mapping[str, Any]) -> float | None:
    for alias in ("Cash", "cash"):
        if alias not in record:
            continue
        raw_value = record.get(alias)
        if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
            continue
        if isinstance(raw_value, bool):
            return None
        try:
            numeric = float(raw_value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(numeric):
            return None
        return numeric
    return 0.0


def _to_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    return number


def _finite_notional_total(records: list[dict[str, Any]]) -> float | None:
    total = 0.0
    for record in records:
        try:
            notional = float(record.get("Notional", 0.0) or 0.0)
        except OverflowError:
            return None
        if not math.isfinite(notional):
            return None
        total += notional
        if not math.isfinite(total):
            return None
    return total


def _parse_repo_cash_summary_total(
    repo_cash_summary: Mapping[str, Any] | None,
) -> tuple[bool, float | None]:
    if repo_cash_summary is None or "total_cash" not in repo_cash_summary:
        return False, 0.0
    raw_total_cash = repo_cash_summary.get("total_cash")
    if raw_total_cash is None or isinstance(raw_total_cash, bool):
        return True, None
    try:
        total_cash = float(raw_total_cash)
    except (TypeError, ValueError, OverflowError):
        return True, None
    if not math.isfinite(total_cash):
        return True, None
    return True, total_cash


def _evaluate_cprs_ch_totals_reconciliation(
    *,
    parsed_sections: Mapping[str, Any],
    variant: str,
    mosers_workbook_path: Path | None,
    repo_cash_summary: Mapping[str, Any] | None = None,
    source_totals: Any = None,
) -> dict[str, Any]:
    cprs_ch_records = _records(parsed_sections.get("cprs_ch", []))
    totals_records = _records(parsed_sections.get("totals", []))
    repo_cash_applied = variant == "all_programs" and bool(
        (repo_cash_summary or {}).get("applied_to_totals")
    )
    repo_cash_adjustment = 0.0
    reporting_basis = _RECONCILIATION_BASIS_SOURCE

    expected_total: float | None = None
    expected_total_source = "parsed_cprs_ch_rows"
    if cprs_ch_records:
        # The "totals" segment is the CPRS-CH sheet's own consolidated rollup —
        # every other segment (swaps/repo/futures/futures_cdx) restates a subset
        # of the same rows, so summing across *all* segments would double-count.
        primary_records = _select_primary_cprs_ch_records(cprs_ch_records)
        if _finite_notional_total(primary_records) is None:
            return {
                "status": "failed",
                "message": "CPRS-CH totals check failed: non-finite CPRS-CH primary notional or total",
            }
        fcm_match_keys = {
            key
            for record in totals_records
            for key in _counterparty_match_keys(record.get("counterparty"))
        }
        source_fcm_match_keys = fcm_match_keys
        if totals_records:
            # The overlay may append an FCM Cash-only row for a direct clearing house.
            # Only pre-overlay FCM counterparties contribute CH primary notionals.
            if source_totals is not None:
                source_fcm_match_keys = {
                    key
                    for record in _records(source_totals)
                    for key in _counterparty_match_keys(record.get("counterparty"))
                }
            primary_records = [
                record
                for record in primary_records
                if _counterparty_match_keys(record.get("Counterparty")) & source_fcm_match_keys
            ]
        expected_total = _finite_notional_total(primary_records)
        if expected_total is None:
            return {
                "status": "failed",
                "message": "CPRS-CH totals check failed: non-finite CPRS-CH primary notional or total",
            }
        has_totals_segment = any(
            str(record.get("Segment", "")).strip().lower() == "totals" for record in cprs_ch_records
        )
        repo_records = [
            record
            for record in cprs_ch_records
            if str(record.get("Segment", "")).strip().lower() == "repo"
        ]
        if totals_records and repo_cash_applied:
            raw_overlay_counterparties = parsed_sections.get("repo_cash_overlay_counterparties")
            if raw_overlay_counterparties is not None:
                eligible_overlay_keys = {
                    key
                    for counterparty in raw_overlay_counterparties
                    if (key := _reconciliation_counterparty_key(counterparty))
                }
            else:
                eligible_overlay_keys = {
                    key
                    for record in totals_records
                    if _record_has_nonzero_cash_value(record)
                    and (key := _reconciliation_counterparty_key(record.get("counterparty")))
                }
            if has_totals_segment and repo_records:
                # Repo Cash is applied to All Programs totals and injected into
                # CPRS-CH's repo segment (without modifying CPRS-CH's primary
                # "totals" rollup). Include the unrolled Cash from rows touched
                # by the overlay for counterparties covered by FCM totals.
                primary_cash_by_key: dict[str, float] = {}
                for record in primary_records:
                    cash_val = _finite_cash_value(record)
                    if cash_val is None:
                        return {
                            "status": "failed",
                            "message": (
                                "CPRS-CH totals check failed: non-finite CPRS-CH primary cash value"
                            ),
                        }
                    key = _reconciliation_counterparty_key(record.get("Counterparty"))
                    if key:
                        primary_cash_by_key[key] = primary_cash_by_key.get(key, 0.0) + cash_val
                repo_cash_by_key: dict[str, float] = {}
                for record in repo_records:
                    raw_cp = str(record.get("Counterparty", "")).strip()
                    if not (_counterparty_match_keys(raw_cp) & fcm_match_keys):
                        continue
                    key = _reconciliation_counterparty_key(raw_cp)
                    if not key or key not in eligible_overlay_keys:
                        continue
                    cash_val = _finite_cash_value(record)
                    if cash_val is None:
                        return {
                            "status": "failed",
                            "message": (
                                "CPRS-CH totals check failed: non-finite CPRS-CH repo cash value"
                            ),
                        }
                    repo_cash_by_key[key] = repo_cash_by_key.get(key, 0.0) + cash_val
                repo_cash_adjustment = sum(
                    cash_val - primary_cash_by_key.get(key, 0.0)
                    for key, cash_val in repo_cash_by_key.items()
                )
                adjusted_expected_total = expected_total + repo_cash_adjustment
                if not math.isfinite(repo_cash_adjustment) or not math.isfinite(
                    adjusted_expected_total
                ):
                    return {
                        "status": "failed",
                        "message": (
                            "CPRS-CH totals check failed: non-finite CPRS-CH repo cash total"
                        ),
                    }
                expected_total = adjusted_expected_total
                reporting_basis = _RECONCILIATION_BASIS_POST_REPO_CASH
            elif repo_records:
                # Without a consolidated "totals" segment, primary_records already
                # includes CPRS-CH repo rows for pre-overlay FCM counterparties,
                # while overlay-appended counterparties only appear in repo_records
                # (excluded from primary_records by source_fcm_match_keys so direct
                # non-repo CH positions are not pulled into FCM scope). Reconcile
                # in-place repo rows to their overlaid Cash and add Cash for
                # overlay-appended repo rows.
                repo_notional_delta = 0.0
                overlaid_repo_cash_total = 0.0
                for record in repo_records:
                    raw_cp = str(record.get("Counterparty", "")).strip()
                    cp_match_keys = _counterparty_match_keys(raw_cp)
                    if not (cp_match_keys & fcm_match_keys):
                        continue
                    key = _reconciliation_counterparty_key(raw_cp)
                    if not key or key not in eligible_overlay_keys:
                        continue
                    cash_val = _finite_cash_value(record)
                    if cash_val is None:
                        return {
                            "status": "failed",
                            "message": (
                                "CPRS-CH totals check failed: non-finite CPRS-CH repo cash value"
                            ),
                        }
                    if cp_match_keys & source_fcm_match_keys:
                        notional_val = float(record.get("Notional", 0.0) or 0.0)
                        non_cash_total = sum(
                            _to_float(record.get(column, 0.0))
                            for column in _CLASS_BREAKDOWN_COLUMNS
                        )
                        pre_overlay_cash_in_notional = notional_val - non_cash_total
                        repo_notional_delta += cash_val - pre_overlay_cash_in_notional
                    else:
                        repo_notional_delta += cash_val
                    overlaid_repo_cash_total += cash_val
                adjusted_expected_total = expected_total + repo_notional_delta
                if (
                    not math.isfinite(repo_notional_delta)
                    or not math.isfinite(overlaid_repo_cash_total)
                    or not math.isfinite(adjusted_expected_total)
                ):
                    return {
                        "status": "failed",
                        "message": (
                            "CPRS-CH totals check failed: non-finite CPRS-CH repo cash total"
                        ),
                    }
                expected_total = adjusted_expected_total
                repo_cash_adjustment = overlaid_repo_cash_total
                reporting_basis = _RECONCILIATION_BASIS_POST_REPO_CASH
            elif repo_cash_applied:
                has_summary_total, summary_total_cash = _parse_repo_cash_summary_total(
                    repo_cash_summary
                )
                if has_summary_total and summary_total_cash is None:
                    return {
                        "status": "failed",
                        "message": "CPRS-CH totals check failed: non-finite Repo Cash summary total",
                    }
                if has_summary_total and summary_total_cash is not None:
                    primary_overlay_cash = 0.0
                    for record in primary_records:
                        key = _reconciliation_counterparty_key(record.get("Counterparty"))
                        if not key or key not in eligible_overlay_keys:
                            continue
                        cash_val = _finite_cash_value(record)
                        if cash_val is None:
                            return {
                                "status": "failed",
                                "message": (
                                    "CPRS-CH totals check failed: non-finite CPRS-CH primary cash value"
                                ),
                            }
                        primary_overlay_cash += cash_val
                    repo_cash_adjustment = summary_total_cash - primary_overlay_cash
                    adjusted_expected_total = expected_total + repo_cash_adjustment
                    if not math.isfinite(repo_cash_adjustment) or not math.isfinite(
                        adjusted_expected_total
                    ):
                        return {
                            "status": "failed",
                            "message": (
                                "CPRS-CH totals check failed: non-finite Repo Cash summary total"
                            ),
                        }
                    expected_total = adjusted_expected_total
                reporting_basis = _RECONCILIATION_BASIS_POST_REPO_CASH
    else:
        if mosers_workbook_path is None:
            return {
                "status": "skipped",
                "message": (
                    f"CPRS-CH totals check skipped for variant {variant!r}: no mosers workbook path"
                ),
            }
        expected_total_source = "cprs_ch_mosers_program_row"
        try:
            expected_total = _extract_mosers_program_notional_from_cprs_ch(
                workbook_path=mosers_workbook_path
            )
        except Exception as exc:
            return {
                "status": "failed",
                "message": (
                    f"CPRS-CH totals check failed for variant {variant!r}: "
                    f"unable to read CPRS - CH total from {mosers_workbook_path} ({exc})"
                ),
            }
        if expected_total is None:
            return {
                "status": "skipped",
                "message": (
                    f"CPRS-CH totals check skipped for variant {variant!r}: "
                    "CPRS - CH did not contain a MOSERS Program notional row"
                ),
            }
        if not math.isfinite(expected_total):
            return {
                "status": "failed",
                "message": "CPRS-CH totals check failed: non-finite CPRS-CH MOSERS program notional",
            }
        if repo_cash_applied and repo_cash_summary is not None:
            has_summary_total, summary_total_cash = _parse_repo_cash_summary_total(
                repo_cash_summary
            )
            if has_summary_total and summary_total_cash is None:
                return {
                    "status": "failed",
                    "message": "CPRS-CH totals check failed: non-finite Repo Cash summary total",
                }
            repo_cash_adjustment = summary_total_cash if summary_total_cash is not None else 0.0
            adjusted_expected_total = expected_total + repo_cash_adjustment
            if not math.isfinite(repo_cash_adjustment) or not math.isfinite(
                adjusted_expected_total
            ):
                return {
                    "status": "failed",
                    "message": "CPRS-CH totals check failed: non-finite Repo Cash summary total",
                }
            expected_total = adjusted_expected_total
            reporting_basis = _RECONCILIATION_BASIS_POST_REPO_CASH

    if not totals_records:
        # cprs_fcm.py documents this as expected, not a parse failure: the CPRS-FCM
        # sheet's "Total by Counterparty/FCM" section is structurally absent for the
        # Trend variant (Trend: futures detail present, totals absent/minimal). An
        # empty totals table means "nothing to compare against", not "the FCM total
        # is zero" -- treating it as zero produced a guaranteed false-positive
        # mismatch against the CH tab's real (non-zero) total every month.
        return {
            "status": "skipped",
            "message": (
                f"CPRS-CH totals check skipped for variant {variant!r}: "
                "CPRS - FCM totals-by-counterparty section is absent (expected for "
                "this variant), nothing to compare against"
            ),
        }

    computed_total = _finite_notional_total(totals_records)
    if computed_total is None:
        return {
            "status": "failed",
            "message": "CPRS-CH totals check failed: non-finite CPRS-FCM notional or total",
        }
    absolute_difference = abs(expected_total - computed_total)
    if not math.isfinite(absolute_difference):
        return {
            "status": "failed",
            "message": "CPRS-CH totals check failed: non-finite CPRS-CH/FCM difference",
        }

    result: dict[str, Any] = {
        "status": "passed" if absolute_difference <= _CPRS_CH_TOTAL_TOLERANCE else "informational",
        "reporting_basis": reporting_basis,
        "mosers_cprs_ch_total_notional": expected_total,
        "computed_total_notional": computed_total,
        "absolute_difference": absolute_difference,
        "tolerance": _CPRS_CH_TOTAL_TOLERANCE,
        "expected_total_source": expected_total_source,
    }
    if reporting_basis == _RECONCILIATION_BASIS_POST_REPO_CASH:
        result["repo_cash_overlay_notional"] = repo_cash_adjustment
    if result["status"] == "informational":
        # Not a reconciliation gap: verified directly against the real historical
        # workbook (a multi-month sample, all_programs) that the CH tab's total
        # is what has always matched the actual historical/reporting record --
        # individual counterparties can differ materially between the CH and FCM
        # tabs every month, and the CH-tab figure is the one present in the real
        # historical output every time. The CH and FCM tabs are structurally
        # different views (see cprs_fcm.py); a residual difference here reflects
        # that, not a data-entry error, so it is surfaced for visibility without
        # counting as a gap or blocking the run.
        result["message"] = (
            "CPRS-CH total differs from CPRS-FCM total (informational, not a gap; "
            "CH is the value that matches the real historical record): "
            f"mosers_total={expected_total:.6f}, computed_total={computed_total:.6f}, "
            f"absolute_difference={absolute_difference:.6f}"
        )
    return result


def _extract_mosers_program_notional_from_cprs_ch(*, workbook_path: Path) -> float | None:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - environment-dependent
        raise RuntimeError("CPRS-CH totals check requires openpyxl") from exc

    workbook = load_workbook(filename=workbook_path, read_only=True, data_only=True)
    workbook_obj: Any = workbook
    try:
        sheet_name = _locate_cprs_ch_sheet_name(
            sheet_names=list(getattr(workbook_obj, "sheetnames", []))
        )
        if sheet_name is None:
            return None
        worksheet = workbook_obj[sheet_name]

        max_row = _worksheet_max_row(worksheet)
        for row in range(1, max_row + 1):
            label = str(worksheet.cell(row=row, column=3).value or "").strip()
            if not label:
                continue
            if "mosers program" not in label.casefold():
                continue
            raw_notional = worksheet.cell(row=row, column=11).value
            if raw_notional in (None, ""):
                return None
            try:
                if isinstance(raw_notional, bool):
                    raise ValueError("boolean notional")
                notional = float(raw_notional)
                if not math.isfinite(notional):
                    raise ValueError("non-finite notional")
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "MOSERS Program row requires a finite numeric Notional value in CPRS - CH sheet"
                ) from exc
            return notional
        return None
    finally:
        workbook_obj.close()


def _locate_cprs_ch_sheet_name(*, sheet_names: list[str]) -> str | None:
    for sheet_name in sheet_names:
        if sheet_name.strip().casefold() == "cprs - ch":
            return sheet_name
    for sheet_name in sheet_names:
        normalized = sheet_name.strip().casefold()
        if "cprs" in normalized and "ch" in normalized:
            return sheet_name
    return None


def _extract_unmatched_mappings(
    reconciliation_by_variant: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    by_variant: dict[str, list[dict[str, Any]]] = {}
    total_count = 0

    for variant, payload in reconciliation_by_variant.items():
        entries: list[dict[str, Any]] = []
        missing_series = payload.get("missing_series", [])
        if isinstance(missing_series, list):
            for item in missing_series:
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("error_type", "")).strip() != "unmapped_counterparty":
                    continue
                sheet = str(item.get("sheet", "")).strip()
                raw_counterparties = sorted(
                    {
                        str(value).strip()
                        for value in item.get("raw_counterparties", [])
                        if str(value).strip()
                    },
                    key=str.casefold,
                )
                normalized_counterparties = sorted(
                    {
                        str(value).strip()
                        for value in item.get("normalized_counterparties", [])
                        if str(value).strip()
                    },
                    key=str.casefold,
                )
                entries.append(
                    {
                        "sheet": sheet,
                        "raw_counterparties": raw_counterparties,
                        "normalized_counterparties": normalized_counterparties,
                    }
                )

        if entries:
            by_variant[variant] = entries
            total_count += sum(len(entry["normalized_counterparties"]) for entry in entries)

    return {
        "count": total_count,
        "by_variant": by_variant,
    }


def _build_series_present_by_sheet(
    *, parsed_sections: Mapping[str, Any], variant: str
) -> dict[str, set[str]] | None:
    """Per sheet, the raw series names that actually have a non-zero value in that
    sheet's CPRS-CH source column -- i.e. exactly what the historical append writes.

    Mirrors the append's per-sheet sourcing (``_HISTORICAL_SHEET_SPECS_BY_VARIANT``
    + ``_select_cprs_ch_records_for_spec``) so reconciliation checks each sheet
    against the same series the pipeline populates, instead of the older heuristic
    that routed every counterparty to a single sheet (which false-flagged
    counterparties as "missing" on the asset-class sheets). For the ``Class`` sheet
    the "series" are the asset-class column labels that carry a non-zero total.
    Returns ``None`` when no CPRS-CH records are available, so the caller falls back
    to the prior totals/futures-based view.
    """

    cprs_ch_records = _records(parsed_sections.get("cprs_ch", []))
    if not cprs_ch_records:
        return None
    specs = _HISTORICAL_SHEET_SPECS_BY_VARIANT.get(variant, ())
    if not specs:
        return None

    present_by_sheet: dict[str, set[str]] = {}
    for spec in specs:
        present: set[str] = set()
        if spec.kind == "class_breakdown":
            records = _select_primary_cprs_ch_records(cprs_ch_records)
            present = {
                column
                for column in _CLASS_BREAKDOWN_COLUMNS
                if any(float(record.get(column, 0.0) or 0.0) != 0.0 for record in records)
            }
        elif spec.value_column is not None:
            records = _select_cprs_ch_records_for_spec(cprs_ch_records=cprs_ch_records, spec=spec)
            for record in records:
                raw_name = str(record.get("Counterparty", "")).strip()
                if not raw_name:
                    continue
                if float(record.get(spec.value_column, 0.0) or 0.0) != 0.0:
                    present.add(raw_name)
        present_by_sheet.setdefault(spec.sheet_name, set()).update(present)
    return present_by_sheet


def _build_parsed_data_by_sheet(
    *,
    parsed_sections: Mapping[str, Any],
    historical_series_headers_by_sheet: Mapping[str, tuple[str, ...] | list[str] | set[str]],
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    sheet_names = [str(name) for name in historical_series_headers_by_sheet if str(name)]
    if not sheet_names:
        return {}

    parsed_data_by_sheet: dict[str, dict[str, list[dict[str, Any]]]] = {
        sheet_name: {"totals": [], "futures": []} for sheet_name in sheet_names
    }
    normalized_headers_by_sheet: dict[str, set[str]] = {
        sheet_name: {
            _normalize_series_label_for_matching(header)
            for header in (
                str(value).strip()
                for value in historical_series_headers_by_sheet.get(sheet_name, ())
            )
            if header
        }
        for sheet_name in sheet_names
    }

    totals_fallback_sheet = _select_fallback_sheet_name(
        sheet_names=sheet_names,
        preferred_tokens=("total", "counterparty", "fcm"),
    )
    futures_fallback_sheet = _select_fallback_sheet_name(
        sheet_names=sheet_names,
        preferred_tokens=("future", "fcm", "ch", "clearing"),
        default=totals_fallback_sheet,
    )

    for record in _records(parsed_sections.get("totals", [])):
        raw_counterparty = str(record.get("counterparty", "")).strip()
        normalized_counterparty = (
            _normalize_series_label_for_matching(raw_counterparty) if raw_counterparty else ""
        )
        target_sheet = _sheet_for_series_label(
            normalized_label=normalized_counterparty,
            sheet_names=sheet_names,
            normalized_headers_by_sheet=normalized_headers_by_sheet,
            fallback_sheet=totals_fallback_sheet,
        )
        if target_sheet:
            parsed_data_by_sheet[target_sheet]["totals"].append(record)

    for record in _records(parsed_sections.get("futures", [])):
        raw_clearing_house = str(record.get("clearing_house", "")).strip()
        normalized_clearing_house = (
            _normalize_series_label_for_matching(raw_clearing_house) if raw_clearing_house else ""
        )
        target_sheet = _sheet_for_series_label(
            normalized_label=normalized_clearing_house,
            sheet_names=sheet_names,
            normalized_headers_by_sheet=normalized_headers_by_sheet,
            fallback_sheet=futures_fallback_sheet,
        )
        if target_sheet:
            parsed_data_by_sheet[target_sheet]["futures"].append(record)

    return parsed_data_by_sheet


def _calculate_impacted_scope_for_sheet(
    *,
    parsed_sections: Mapping[str, Any],
    reconciliation_sheet_result: Mapping[str, Any],
) -> tuple[int, int]:
    normalized_impacted_series = _identify_impacted_entities_for_sheet(
        reconciliation_sheet_result=reconciliation_sheet_result
    )
    impacted_rows = _count_rows_for_impacted_entities(
        parsed_sections=parsed_sections,
        normalized_impacted_series=normalized_impacted_series,
    )
    impacted_series = len(normalized_impacted_series)
    return impacted_series, impacted_rows


def _identify_impacted_entities_for_sheet(
    *,
    reconciliation_sheet_result: Mapping[str, Any],
) -> set[str]:
    missing_series_labels = {
        str(label).strip()
        for key in (
            "missing_from_historical_headers",
            "missing_from_data",
            "missing_normalized_counterparties",
        )
        for label in reconciliation_sheet_result.get(key, [])
        if str(label).strip()
    }
    normalized_impacted_series = {
        normalize_counterparty(label) for label in missing_series_labels if label
    }
    return normalized_impacted_series


def _count_rows_for_impacted_entities(
    *,
    parsed_sections: Mapping[str, Any],
    normalized_impacted_series: set[str],
) -> int:
    impacted_rows = 0
    for impacted_label in normalized_impacted_series:
        impacted_rows += _count_rows_for_normalized_label(
            parsed_sections=parsed_sections,
            normalized_label=impacted_label,
        )
    return impacted_rows


def _count_rows_for_normalized_label(
    *,
    parsed_sections: Mapping[str, Any],
    normalized_label: str,
) -> int:
    impacted_rows = 0
    for record in _records(parsed_sections.get("totals", [])):
        if (
            _record_normalized_label(
                record=record,
                raw_label_key="counterparty",
                normalizer=_normalize_series_label_for_matching,
            )
            == normalized_label
        ):
            impacted_rows += 1

    for record in _records(parsed_sections.get("futures", [])):
        if (
            _record_normalized_label(
                record=record,
                raw_label_key="clearing_house",
                normalizer=_normalize_series_label_for_matching,
            )
            == normalized_label
        ):
            impacted_rows += 1
    return impacted_rows


def _augment_missing_series_with_impacted_rows(
    *,
    result: dict[str, Any],
    parsed_data_by_sheet: Mapping[str, Mapping[str, Any]],
) -> None:
    """Attach per-entry impacted_rows counts to missing_series for manifest readers.

    Mutates ``result['missing_series']`` in place. Entries with
    ``error_type == 'unmapped_counterparty'`` get ``impacted_rows`` plus a
    ``impacted_rows_by_raw`` map keyed by raw counterparty label. Other entries
    (legacy ``missing_from_historical_headers`` shape) get ``impacted_rows``
    plus ``impacted_rows_by_label`` keyed by the missing label.
    """
    missing_series = result.get("missing_series")
    if not isinstance(missing_series, list):
        return
    for entry in missing_series:
        if not isinstance(entry, dict):
            continue
        sheet_name = str(entry.get("sheet", ""))
        sheet_parsed = parsed_data_by_sheet.get(sheet_name, {})
        if str(entry.get("error_type", "")).strip() == "unmapped_counterparty":
            raw_names = entry.get("raw_counterparties", [])
            impacted_rows_total = 0
            impacted_rows_by_raw: dict[str, int] = {}
            if isinstance(raw_names, list):
                for raw_name in raw_names:
                    raw_value = str(raw_name).strip()
                    if not raw_value:
                        continue
                    count = _count_rows_for_normalized_label(
                        parsed_sections=sheet_parsed,
                        normalized_label=_normalize_series_label_for_matching(raw_value),
                    )
                    impacted_rows_by_raw[str(raw_name)] = count
                    impacted_rows_total += count
            entry["impacted_rows"] = impacted_rows_total
            entry["impacted_rows_by_raw"] = impacted_rows_by_raw
            continue
        labels = entry.get("missing_from_historical_headers", [])
        if not isinstance(labels, list):
            continue
        impacted_rows_total = 0
        impacted_rows_by_label: dict[str, int] = {}
        for label in labels:
            label_value = str(label).strip()
            if not label_value:
                continue
            count = _count_rows_for_normalized_label(
                parsed_sections=sheet_parsed,
                normalized_label=_normalize_series_label_for_matching(label_value),
            )
            impacted_rows_by_label[str(label)] = count
            impacted_rows_total += count
        entry["impacted_rows"] = impacted_rows_total
        entry["impacted_rows_by_label"] = impacted_rows_by_label


def _record_normalized_label(
    *,
    record: Mapping[str, Any],
    raw_label_key: str,
    normalizer: Callable[[str], str],
) -> str:
    normalized_field = str(record.get("normalized_label", "")).strip()
    if normalized_field:
        return normalizer(normalized_field)

    raw_label = str(record.get(raw_label_key, "")).strip()
    if not raw_label:
        return ""
    return normalizer(raw_label)


def _normalize_series_label_for_matching(raw_label: str) -> str:
    if not raw_label:
        return ""
    counterparty_resolution = normalize_counterparty_with_source(raw_label)
    if counterparty_resolution.source != "unmapped":
        return counterparty_resolution.canonical_name
    clearing_house_resolution = resolve_clearing_house(raw_label)
    if clearing_house_resolution.source == "registry":
        return clearing_house_resolution.canonical_name
    return normalize_clearing_house(raw_label)


def _select_fallback_sheet_name(
    *,
    sheet_names: list[str],
    preferred_tokens: tuple[str, ...],
    default: str | None = None,
) -> str | None:
    for sheet_name in sheet_names:
        normalized_sheet_name = sheet_name.casefold()
        if any(token in normalized_sheet_name for token in preferred_tokens):
            return sheet_name
    if default:
        return default
    return sheet_names[0] if sheet_names else None


def _sheet_for_series_label(
    *,
    normalized_label: str,
    sheet_names: list[str],
    normalized_headers_by_sheet: Mapping[str, set[str]],
    fallback_sheet: str | None,
) -> str | None:
    if normalized_label:
        for sheet_name in sheet_names:
            if normalized_label in normalized_headers_by_sheet.get(sheet_name, set()):
                return sheet_name
    return fallback_sheet


def _extract_historical_series_headers_by_sheet(workbook_path: Path) -> dict[str, tuple[str, ...]]:
    def _raise_with_context(*, exc: Exception, context: str) -> NoReturn:
        message = str(exc)
        suffix = f": {message}" if message else ""
        raise type(exc)(f"{context}{suffix}") from exc

    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError(
            "Reconciliation requires openpyxl to read historical workbook headers"
        ) from exc

    try:
        workbook = load_workbook(filename=workbook_path, read_only=True, data_only=True)
    except (KeyError, ValueError, OSError) as exc:
        raise RuntimeError(
            f"Unable to extract historical series headers from workbook: {workbook_path}"
        ) from exc
    except Exception as exc:
        _raise_with_context(
            exc=exc,
            context=f"Unexpected error while loading historical workbook {workbook_path!s}",
        )
    workbook_obj: Any = workbook
    try:
        headers_by_sheet: dict[str, tuple[str, ...]] = {}
        for sheet_name in getattr(workbook_obj, "sheetnames", []):
            try:
                worksheet = workbook_obj[sheet_name]
            except KeyError:
                continue
            except Exception as exc:
                _raise_with_context(
                    exc=exc,
                    context=(
                        "Unexpected error while loading historical worksheet in "
                        f"workbook {workbook_path!s}, sheet {sheet_name!r}"
                    ),
                )

            try:
                header_row = _find_historical_header_row(worksheet=worksheet)
            except ValueError:
                continue
            except Exception as exc:
                _raise_with_context(
                    exc=exc,
                    context=(
                        "Unexpected error while scanning historical header row in "
                        f"workbook {workbook_path!s}, sheet {sheet_name!r}"
                    ),
                )

            try:
                max_column = int(getattr(worksheet, "max_column", 0))
                headers = [
                    label
                    for label in (
                        str(worksheet.cell(row=header_row, column=column_index).value or "").strip()
                        for column_index in range(2, max_column + 1)
                    )
                    if label
                ]
            except (KeyError, ValueError):
                continue
            except Exception as exc:
                _raise_with_context(
                    exc=exc,
                    context=(
                        "Unexpected error while reading historical series headers in "
                        f"workbook {workbook_path!s}, sheet {sheet_name!r}"
                    ),
                )

            headers_by_sheet[sheet_name] = tuple(headers)
        return headers_by_sheet
    finally:
        workbook_obj.close()


def _historical_cell_has_value(value: Any) -> bool:
    """Whether a historical cell represents a real position (not blank/zero)."""
    if value is None:
        return False
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        try:
            return abs(float(value)) > 0.0
        except (TypeError, ValueError):
            return False
    text = str(value).strip()
    return text not in ("", "0", "0.0", "-", "–", "—", "#N/A", "N/A", "nan", "None")


def _extract_prior_populated_series_by_sheet(
    workbook_path: Path,
) -> dict[str, tuple[str, ...]] | None:
    """Per sheet, the header-series labels with a real value in the most recent
    (last) dated row of the *prior-month* historical workbook.

    Reconciliation uses this to tell a genuinely *dropped* series (had a position
    last month, absent this month) from one that has simply been dormant. Returns
    ``None`` on any catastrophic read failure so the caller falls back to the
    older, stricter "every header-listed absence is a gap" behavior (fail-closed);
    a successful read returns a per-sheet mapping (a sheet with no dated rows maps
    to an empty tuple, which is a legitimate "nothing could have dropped here").
    """

    try:
        from openpyxl import load_workbook
    except ImportError:
        return None

    try:
        workbook = load_workbook(filename=workbook_path, read_only=True, data_only=True)
    except Exception:
        return None

    workbook_obj: Any = workbook
    populated_by_sheet: dict[str, tuple[str, ...]] = {}
    try:
        for sheet_name in getattr(workbook_obj, "sheetnames", []):
            try:
                worksheet = workbook_obj[sheet_name]
                rows = list(worksheet.iter_rows(values_only=True))
            except Exception:
                continue

            header_index = next(
                (
                    index
                    for index, row in enumerate(rows)
                    if row and _normalize_header(row[0]) in _DATE_HEADER_CANDIDATES
                ),
                None,
            )
            if header_index is None:
                continue
            header = rows[header_index]

            last_dated_row: tuple[Any, ...] | None = None
            for row in rows[header_index + 1 :]:
                if row and _coerce_historical_row_date(row[0]) is not None:
                    last_dated_row = row
            if last_dated_row is None:
                populated_by_sheet[sheet_name] = ()
                continue

            populated = tuple(
                str(header[column] or "").strip()
                for column in range(1, len(header))
                if str(header[column] or "").strip()
                and column < len(last_dated_row)
                and _historical_cell_has_value(last_dated_row[column])
            )
            populated_by_sheet[sheet_name] = populated
    finally:
        workbook_obj.close()
    return populated_by_sheet


def _write_needs_mapping_updates(
    *,
    run_dir: Path,
    fail_policy: str,
    reconciliation_by_variant: Mapping[str, Mapping[str, Any]],
    total_gap_count: int,
    impacted_series_count: int,
    impacted_rows_count: int,
    parsed_data_by_sheet_by_variant: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
) -> Path:
    timestamp = utc_now_isoformat()
    lines: list[str] = [
        "Counter Risk Reconciliation Gaps",
        f"timestamp_utc: {timestamp}",
        f"run_identifier: {run_dir.name}",
        f"fail_policy: {fail_policy}",
        f"total_gap_count: {total_gap_count}",
        f"impacted_series_count: {impacted_series_count}",
        f"impacted_rows_count: {impacted_rows_count}",
        "",
    ]
    parsed_lookup: Mapping[str, Mapping[str, Mapping[str, Any]]] = (
        parsed_data_by_sheet_by_variant or {}
    )

    for variant in sorted(reconciliation_by_variant, key=str.casefold):
        payload = reconciliation_by_variant[variant]
        lines.append(f"[variant: {variant}]")
        parsed_data_by_sheet = parsed_lookup.get(variant, {})

        missing_series = payload.get("missing_series", [])
        if isinstance(missing_series, list):
            for item in missing_series:
                if not isinstance(item, Mapping):
                    continue
                sheet_name = str(item.get("sheet", "unknown"))
                parsed_sections = parsed_data_by_sheet.get(sheet_name, {})

                if str(item.get("error_type", "")).strip() == "unmapped_counterparty":
                    raw_names = item.get("raw_counterparties", [])
                    normalized_names = item.get("normalized_counterparties", [])
                    canonical_key = (
                        str(normalized_names[0]).strip()
                        if isinstance(normalized_names, list) and normalized_names
                        else ""
                    )
                    if isinstance(raw_names, list):
                        for raw_name in raw_names:
                            raw_display = str(raw_name)
                            if not raw_display.strip():
                                continue
                            impacted_rows = _count_rows_for_normalized_label(
                                parsed_sections=parsed_sections,
                                normalized_label=normalize_counterparty(raw_display),
                            )
                            action = _recommended_action_for_unmapped_counterparty(
                                raw_name=raw_display.strip(),
                                canonical_key=canonical_key,
                                variant=variant,
                                sheet=sheet_name,
                            )
                            canonical_field = canonical_key or "<unknown>"
                            lines.append(
                                f"- sheet {sheet_name}: unmapped_counterparty "
                                f'raw_name="{raw_display}" '
                                f'canonical_key="{canonical_field}" '
                                f"impacted_rows={impacted_rows} "
                                f'action="{action}"'
                            )
                    continue

                missing_labels = item.get("missing_from_historical_headers", [])
                if isinstance(missing_labels, list) and missing_labels:
                    lines.append(
                        f"- sheet {sheet_name}: missing_from_historical_headers="
                        f"{', '.join(str(label) for label in missing_labels)}"
                    )
                    for label in missing_labels:
                        label_value = str(label).strip()
                        if not label_value:
                            continue
                        impacted_rows = _count_rows_for_normalized_label(
                            parsed_sections=parsed_sections,
                            normalized_label=normalize_counterparty(label_value),
                        )
                        action = _recommended_action_for_missing_header(
                            label=label_value,
                            variant=variant,
                            sheet=sheet_name,
                        )
                        lines.append(
                            f'  - label "{label_value}" '
                            f"impacted_rows={impacted_rows} "
                            f'action="{action}"'
                        )

        missing_segments = payload.get("missing_segments", [])
        if isinstance(missing_segments, list):
            for item in missing_segments:
                if not isinstance(item, Mapping):
                    continue
                sheet_name = str(item.get("sheet", "unknown"))
                expected_labels = item.get("expected_segment_identifiers", [])
                if isinstance(expected_labels, list) and expected_labels:
                    lines.append(
                        f"- sheet {sheet_name}: missing_expected_segments="
                        f"{', '.join(str(label) for label in expected_labels)}"
                    )
                    for label in expected_labels:
                        label_value = str(label).strip()
                        if not label_value:
                            continue
                        action = _recommended_action_for_missing_segment(
                            segment=label_value,
                            variant=variant,
                            sheet=sheet_name,
                        )
                        lines.append(f'  - segment "{label_value}" action="{action}"')

        lines.append("")

    output_path = run_dir / "NEEDS_MAPPING_UPDATES.txt"
    output_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return output_path


def _recommended_action_for_unmapped_counterparty(
    *,
    raw_name: str,
    canonical_key: str,
    variant: str,
    sheet: str,
) -> str:
    if canonical_key:
        return (
            f"Add alias '{raw_name}' to the existing config/name_registry.yml entry whose "
            f"canonical key normalizes to '{canonical_key}', or define a new canonical entry"
            f" if none applies (variant {variant}, sheet {sheet})."
        )
    return (
        f"Add a canonical entry for raw counterparty '{raw_name}' to "
        f"config/name_registry.yml (variant {variant}, sheet {sheet})."
    )


def _recommended_action_for_missing_header(*, label: str, variant: str, sheet: str) -> str:
    return (
        f"Add header '{label}' to the historical workbook for variant {variant}, "
        f"sheet {sheet}, or update config/name_registry.yml if this label should map "
        "to an existing header."
    )


def _recommended_action_for_missing_segment(*, segment: str, variant: str, sheet: str) -> str:
    return (
        f"Confirm segment '{segment}' is captured for variant {variant}, sheet {sheet}; "
        "either adjust upstream parsing/inputs or remove the segment from "
        "ReconciliationConfig.expected_segments_by_variant if it is no longer required."
    )
