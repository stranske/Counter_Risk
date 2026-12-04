"""Data-driven MOSERS workbook generation from raw NISA inputs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from counter_risk.mosers.template import (
    find_row_containing_text,
    load_mosers_template_workbook,
    normalize_template_text,
    resolve_marker_bound_range,
)
from counter_risk.parsers.nisa import (
    NisaAllProgramsData,
    NisaTotalsRow,
    parse_nisa_all_programs,
)
from counter_risk.parsers.nisa_ex_trend import parse_nisa_ex_trend
from counter_risk.parsers.nisa_trend import parse_nisa_trend

type Workbook = Any
type Worksheet = Any

__all__ = [
    "MosersAllProgramsOutputStructure",
    "MosersLayoutOverflow",
    "generate_mosers_workbook",
    "generate_mosers_workbook_ex_trend",
    "generate_mosers_workbook_trend",
    "get_mosers_all_programs_output_structure",
    "get_mosers_ex_trend_output_structure",
    "get_mosers_trend_output_structure",
    "load_mosers_template_workbook",
]

_REQUIRED_SHEETS = ("CPRS - CH", "CPRS - FCM")
_TARGET_SHEET = "CPRS - CH"
_FCM_SHEET = "CPRS - FCM"
_PROGRAM_NAME_CELL = "B5"
_CH_METRIC_START_MARKER = "Goldman Sachs"
_CH_METRIC_END_MARKER = "Credit Agricole"
_CH_METRIC_REQUIRED_HEADERS: tuple[tuple[str, ...], ...] = (
    ("Annualized Volatility",),
    ("Allocation %", "%"),
)
_CH_METRIC_SOURCE_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "annualized_volatility": ("Annualized Volatility",),
    "allocation_percentage": ("Allocation %", "%"),
}
_CH_TOTALS_MARKER = "Total by Counterparty/Clearing House"
_CH_TOTALS_STOP_MARKERS = ("Total Current Exposure", "MOSERS Program", "Notional Breakdown")
_FCM_TOTALS_MARKER = "Total by Counterparty/ FCM"
_FCM_TOTALS_STOP_MARKERS = ("FUTURES DETAIL",)
_PLUG_VALUES_SOURCE_NAME = "totals_rows"
_PLUG_VALUES_APPLICABLE_VARIANTS = ("all_programs", "ex_trend", "trend")


@dataclass(frozen=True)
class MosersAllProgramsOutputStructure:
    """Expected MOSERS workbook layout for All Programs generation."""

    required_sheets: tuple[str, ...]
    cprs_ch_sheet: str
    program_name_cell: str
    cprs_ch_metric_start_row: int
    cprs_ch_metric_end_row: int


@dataclass(frozen=True)
class MosersColumnTransform:
    """Single source-to-target mapping used by MOSERS workbook generation."""

    source_metric: str
    target_column: str


@dataclass(frozen=True)
class MosersAllProgramsTransformationScope:
    """Core transformation contract for All Programs MOSERS workbook generation."""

    totals_source_name: str
    cprs_ch_transforms: tuple[MosersColumnTransform, ...]
    overflow_policy: str
    underflow_policy: str


@dataclass(frozen=True)
class MosersLayoutOverflow:
    """Source rows omitted from a fixed-size MOSERS workbook section."""

    variant: str
    sheet: str
    section_marker: str
    dropped_count: int
    slot_limit: int


@dataclass(frozen=True)
class MosersPlugValueFieldMapping:
    """Single source-field to target-column mapping for plug-values writes."""

    source_field: str
    target_column: str


@dataclass(frozen=True)
class MosersPlugValueStructureMapping:
    """Plug-values mapping contract for one target MOSERS structure section."""

    structure_name: str
    target_sheet: str
    source_rows_name: str
    section_marker: str
    stop_markers: tuple[str, ...]
    field_mappings: tuple[MosersPlugValueFieldMapping, ...]
    applicable_variants: tuple[str, ...]


@dataclass(frozen=True)
class MosersPlugValuesMappingRequirements:
    """All applicable plug-values mappings for MOSERS workbook generation."""

    applicable_variants: tuple[str, ...]
    structure_mappings: tuple[MosersPlugValueStructureMapping, ...]


def get_mosers_all_programs_output_structure() -> MosersAllProgramsOutputStructure:
    """Return the output-structure contract used for All Programs workbook generation."""

    metric_start_row, metric_end_row = _resolve_cprs_ch_metric_row_bounds_from_template()
    return MosersAllProgramsOutputStructure(
        required_sheets=_REQUIRED_SHEETS,
        cprs_ch_sheet=_TARGET_SHEET,
        program_name_cell=_PROGRAM_NAME_CELL,
        cprs_ch_metric_start_row=metric_start_row,
        cprs_ch_metric_end_row=metric_end_row,
    )


def get_mosers_all_programs_transformation_scope() -> MosersAllProgramsTransformationScope:
    """Return the scoped source-to-target mappings for core All Programs transforms."""

    return MosersAllProgramsTransformationScope(
        totals_source_name="totals_rows",
        cprs_ch_transforms=(
            MosersColumnTransform(source_metric="annualized_volatility", target_column="D"),
            MosersColumnTransform(source_metric="allocation_percentage", target_column="E"),
        ),
        overflow_policy="truncate_to_layout",
        underflow_policy="clear_remaining_cells",
    )


def get_mosers_ex_trend_output_structure() -> MosersAllProgramsOutputStructure:
    """Return the output-structure contract used for Ex Trend workbook generation."""

    metric_start_row, metric_end_row = _resolve_cprs_ch_metric_row_bounds_from_template()
    return MosersAllProgramsOutputStructure(
        required_sheets=_REQUIRED_SHEETS,
        cprs_ch_sheet=_TARGET_SHEET,
        program_name_cell=_PROGRAM_NAME_CELL,
        cprs_ch_metric_start_row=metric_start_row,
        cprs_ch_metric_end_row=metric_end_row,
    )


def get_mosers_ex_trend_transformation_scope() -> MosersAllProgramsTransformationScope:
    """Return the scoped source-to-target mappings for Ex Trend transforms."""

    return MosersAllProgramsTransformationScope(
        totals_source_name="totals_rows",
        cprs_ch_transforms=(
            MosersColumnTransform(source_metric="annualized_volatility", target_column="D"),
            MosersColumnTransform(source_metric="allocation_percentage", target_column="E"),
        ),
        overflow_policy="truncate_to_layout",
        underflow_policy="clear_remaining_cells",
    )


def get_mosers_trend_output_structure() -> MosersAllProgramsOutputStructure:
    """Return the output-structure contract used for Trend workbook generation."""

    metric_start_row, metric_end_row = _resolve_cprs_ch_metric_row_bounds_from_template()
    return MosersAllProgramsOutputStructure(
        required_sheets=_REQUIRED_SHEETS,
        cprs_ch_sheet=_TARGET_SHEET,
        program_name_cell=_PROGRAM_NAME_CELL,
        cprs_ch_metric_start_row=metric_start_row,
        cprs_ch_metric_end_row=metric_end_row,
    )


def get_mosers_trend_transformation_scope() -> MosersAllProgramsTransformationScope:
    """Return the scoped source-to-target mappings for Trend transforms."""

    return MosersAllProgramsTransformationScope(
        totals_source_name="totals_rows",
        cprs_ch_transforms=(
            MosersColumnTransform(source_metric="annualized_volatility", target_column="D"),
            MosersColumnTransform(source_metric="allocation_percentage", target_column="E"),
        ),
        overflow_policy="truncate_to_layout",
        underflow_policy="clear_remaining_cells",
    )


def get_mosers_plug_values_mapping_requirements() -> MosersPlugValuesMappingRequirements:
    """Return documented plug-values mappings across all applicable MOSERS structures."""

    totals_field_mappings = (
        MosersPlugValueFieldMapping(source_field="counterparty", target_column="C"),
        MosersPlugValueFieldMapping(source_field="tips", target_column="E"),
        MosersPlugValueFieldMapping(source_field="treasury", target_column="F"),
        MosersPlugValueFieldMapping(source_field="equity", target_column="G"),
        MosersPlugValueFieldMapping(source_field="commodity", target_column="H"),
        MosersPlugValueFieldMapping(source_field="currency", target_column="I"),
        MosersPlugValueFieldMapping(source_field="notional", target_column="K"),
        MosersPlugValueFieldMapping(source_field="notional_change", target_column="L"),
    )
    return MosersPlugValuesMappingRequirements(
        applicable_variants=_PLUG_VALUES_APPLICABLE_VARIANTS,
        structure_mappings=(
            MosersPlugValueStructureMapping(
                structure_name="cprs_ch_totals",
                target_sheet=_TARGET_SHEET,
                source_rows_name=_PLUG_VALUES_SOURCE_NAME,
                section_marker=_CH_TOTALS_MARKER,
                stop_markers=_CH_TOTALS_STOP_MARKERS,
                field_mappings=totals_field_mappings,
                applicable_variants=_PLUG_VALUES_APPLICABLE_VARIANTS,
            ),
            MosersPlugValueStructureMapping(
                structure_name="cprs_fcm_totals",
                target_sheet=_FCM_SHEET,
                source_rows_name=_PLUG_VALUES_SOURCE_NAME,
                section_marker=_FCM_TOTALS_MARKER,
                stop_markers=_FCM_TOTALS_STOP_MARKERS,
                field_mappings=totals_field_mappings,
                applicable_variants=("all_programs", "ex_trend"),
            ),
        ),
    )


def generate_mosers_workbook(
    raw_nisa_path: str | Path, *, overflows: list[MosersLayoutOverflow] | None = None
) -> Workbook:
    """Generate a populated MOSERS workbook from raw NISA input.

    The internal MOSERS template workbook is loaded from package resources,
    parsed NISA values are written to fixed target cells/ranges, and the
    populated openpyxl workbook is returned without writing it to disk.
    If supplied, ``overflows`` receives the sections that dropped input rows.
    """

    return _generate_mosers_workbook_from_parser(
        raw_nisa_path,
        parser=parse_nisa_all_programs,
        structure=get_mosers_all_programs_output_structure(),
        transformation_scope=get_mosers_all_programs_transformation_scope(),
        variant="all_programs",
        overflows=overflows,
    )


def generate_mosers_workbook_ex_trend(
    raw_nisa_path: str | Path, *, overflows: list[MosersLayoutOverflow] | None = None
) -> Workbook:
    """Generate a MOSERS workbook from Ex Trend input and optionally collect overflows."""

    return _generate_mosers_workbook_from_parser(
        raw_nisa_path,
        parser=parse_nisa_ex_trend,
        structure=get_mosers_ex_trend_output_structure(),
        transformation_scope=get_mosers_ex_trend_transformation_scope(),
        variant="ex_trend",
        overflows=overflows,
    )


def generate_mosers_workbook_trend(
    raw_nisa_path: str | Path, *, overflows: list[MosersLayoutOverflow] | None = None
) -> Workbook:
    """Generate a MOSERS workbook from Trend input and optionally collect overflows."""

    return _generate_mosers_workbook_from_parser(
        raw_nisa_path,
        parser=parse_nisa_trend,
        structure=get_mosers_trend_output_structure(),
        transformation_scope=get_mosers_trend_transformation_scope(),
        variant="trend",
        overflows=overflows,
    )


def _generate_mosers_workbook_from_parser(
    raw_nisa_path: str | Path,
    *,
    parser: Callable[[str | Path], NisaAllProgramsData],
    structure: MosersAllProgramsOutputStructure | None = None,
    transformation_scope: MosersAllProgramsTransformationScope | None = None,
    variant: str = "all_programs",
    overflows: list[MosersLayoutOverflow] | None = None,
) -> Workbook:
    resolved_structure = structure or get_mosers_all_programs_output_structure()
    resolved_transformation_scope = (
        transformation_scope or get_mosers_all_programs_transformation_scope()
    )
    parsed = parser(raw_nisa_path)
    workbook = load_mosers_template_workbook()

    missing_sheets = [
        sheet for sheet in resolved_structure.required_sheets if sheet not in workbook.sheetnames
    ]
    if missing_sheets:
        missing = ", ".join(missing_sheets)
        raise ValueError(f"MOSERS template workbook missing required sheet(s): {missing}")

    worksheet = workbook[resolved_structure.cprs_ch_sheet]
    first_program = parsed.ch_rows[0].counterparty if parsed.ch_rows else ""
    worksheet[resolved_structure.program_name_cell] = first_program

    metric_start_row, metric_end_row = _resolve_cprs_ch_metric_row_bounds(worksheet)
    resolved_metric_columns = _resolve_metric_target_columns(
        worksheet=worksheet,
        metrics=tuple(
            transform.source_metric
            for transform in resolved_transformation_scope.cprs_ch_transforms
        ),
        section_start_row=metric_start_row,
        fallback_columns={
            transform.source_metric: transform.target_column
            for transform in resolved_transformation_scope.cprs_ch_transforms
        },
    )
    # Both metric columns write the same input rows to the same section.
    section_overflows: dict[MosersLayoutOverflow, None] = {}
    for transform in resolved_transformation_scope.cprs_ch_transforms:
        target_column = resolved_metric_columns.get(
            transform.source_metric, transform.target_column
        )
        overflow = _write_vertical_values(
            worksheet=worksheet,
            variant=variant,
            section_marker=_CH_METRIC_START_MARKER,
            column_letter=target_column,
            start_row=metric_start_row,
            end_row=metric_end_row,
            values=_build_totals_metric_values(parsed.totals_rows, transform.source_metric),
        )
        if overflow is not None:
            section_overflows[overflow] = None

    plug_values_requirements = get_mosers_plug_values_mapping_requirements()
    for structure_mapping in plug_values_requirements.structure_mappings:
        if variant in structure_mapping.applicable_variants:
            overflow = _write_totals_rows_by_marker(
                worksheet=workbook[structure_mapping.target_sheet],
                variant=variant,
                totals_rows=parsed.totals_rows,
                section_marker=structure_mapping.section_marker,
                stop_markers=structure_mapping.stop_markers,
                field_mappings=structure_mapping.field_mappings,
            )
            if overflow is not None:
                section_overflows[overflow] = None
        else:
            _clear_totals_rows_by_marker(
                worksheet=workbook[structure_mapping.target_sheet],
                section_marker=structure_mapping.section_marker,
                stop_markers=structure_mapping.stop_markers,
                field_mappings=structure_mapping.field_mappings,
            )

    if overflows is not None:
        overflows.extend(section_overflows)
    return workbook


def _build_allocation_percentages(totals_rows: tuple[NisaTotalsRow, ...]) -> list[float]:
    total_notional = sum(row.notional for row in totals_rows)
    if total_notional == 0:
        return [0.0 for _ in totals_rows]
    return [row.notional / total_notional for row in totals_rows]


def _build_totals_metric_values(
    totals_rows: tuple[NisaTotalsRow, ...], source_metric: str
) -> list[float]:
    if source_metric == "annualized_volatility":
        return [row.annualized_volatility for row in totals_rows]
    if source_metric == "allocation_percentage":
        return _build_allocation_percentages(totals_rows)
    raise ValueError(f"Unsupported totals source metric: {source_metric}")


def _write_vertical_values(
    *,
    worksheet: Worksheet,
    variant: str,
    section_marker: str,
    column_letter: str,
    start_row: int,
    end_row: int,
    values: list[float],
) -> MosersLayoutOverflow | None:
    """Write values into a fixed row range and clear remaining cells."""
    total_slots = (end_row - start_row) + 1
    for index in range(total_slots):
        row_number = start_row + index
        cell = f"{column_letter}{row_number}"
        worksheet[cell] = values[index] if index < len(values) else None
    return _describe_overflow(
        variant=variant,
        sheet=worksheet.title,
        section_marker=section_marker,
        row_count=len(values),
        slot_limit=total_slots,
    )


def _write_totals_rows_by_marker(
    *,
    worksheet: Worksheet,
    variant: str,
    totals_rows: tuple[NisaTotalsRow, ...],
    section_marker: str,
    stop_markers: tuple[str, ...],
    field_mappings: tuple[MosersPlugValueFieldMapping, ...],
) -> MosersLayoutOverflow | None:
    section_bounds = _resolve_section_bounds(
        worksheet=worksheet,
        section_marker=section_marker,
        stop_markers=stop_markers,
    )
    if section_bounds is None:
        raise ValueError(
            f"Unable to resolve section marker {section_marker!r} in sheet {worksheet.title!r}."
        )
    start_row, end_row = section_bounds

    total_slots = (end_row - start_row) + 1
    for index in range(total_slots):
        row_number = start_row + index
        if index < len(totals_rows):
            _write_totals_row_values(
                worksheet=worksheet,
                row_number=row_number,
                row=totals_rows[index],
                field_mappings=field_mappings,
            )
            continue
        _clear_totals_row_values(
            worksheet=worksheet, row_number=row_number, field_mappings=field_mappings
        )
    return _describe_overflow(
        variant=variant,
        sheet=worksheet.title,
        section_marker=section_marker,
        row_count=len(totals_rows),
        slot_limit=total_slots,
    )


def _describe_overflow(
    *, variant: str, sheet: str, section_marker: str, row_count: int, slot_limit: int
) -> MosersLayoutOverflow | None:
    if row_count <= slot_limit:
        return None
    return MosersLayoutOverflow(
        variant=variant,
        sheet=sheet,
        section_marker=section_marker,
        dropped_count=row_count - slot_limit,
        slot_limit=slot_limit,
    )


def _clear_totals_rows_by_marker(
    *,
    worksheet: Worksheet,
    section_marker: str,
    stop_markers: tuple[str, ...],
    field_mappings: tuple[MosersPlugValueFieldMapping, ...],
) -> None:
    section_bounds = _resolve_section_bounds(
        worksheet=worksheet,
        section_marker=section_marker,
        stop_markers=stop_markers,
    )
    if section_bounds is None:
        raise ValueError(
            f"Unable to resolve section marker {section_marker!r} in sheet {worksheet.title!r}."
        )
    start_row, end_row = section_bounds
    for row_number in range(start_row, end_row + 1):
        _clear_totals_row_values(
            worksheet=worksheet, row_number=row_number, field_mappings=field_mappings
        )


def _write_totals_row_values(
    *,
    worksheet: Worksheet,
    row_number: int,
    row: NisaTotalsRow,
    field_mappings: tuple[MosersPlugValueFieldMapping, ...],
) -> None:
    for mapping in field_mappings:
        worksheet[f"{mapping.target_column}{row_number}"] = _get_totals_row_field_value(
            row=row, source_field=mapping.source_field
        )


def _clear_totals_row_values(
    *,
    worksheet: Worksheet,
    row_number: int,
    field_mappings: tuple[MosersPlugValueFieldMapping, ...],
) -> None:
    for mapping in field_mappings:
        worksheet[f"{mapping.target_column}{row_number}"] = None


def _get_totals_row_field_value(*, row: NisaTotalsRow, source_field: str) -> Any:
    if not hasattr(row, source_field):
        raise ValueError(f"Unsupported plug-values source field: {source_field}")
    return getattr(row, source_field)


def _find_marker_row(*, worksheet: Worksheet, marker_text: str) -> int | None:
    return find_row_containing_text(worksheet, marker_text)


def _find_stop_row(
    *, worksheet: Worksheet, start_row: int, stop_markers: tuple[str, ...]
) -> int | None:
    candidate_rows = [
        find_row_containing_text(worksheet, marker, min_row=start_row) for marker in stop_markers
    ]
    matches = [row for row in candidate_rows if row is not None]
    if not matches:
        return None
    return min(matches)


def _resolve_section_bounds(
    *,
    worksheet: Worksheet,
    section_marker: str,
    stop_markers: tuple[str, ...],
) -> tuple[int, int] | None:
    marker_row = _find_marker_row(worksheet=worksheet, marker_text=section_marker)
    if marker_row is None:
        return None
    start_row = marker_row + 1
    stop_row = _find_stop_row(worksheet=worksheet, start_row=start_row, stop_markers=stop_markers)
    end_row = (stop_row - 1) if stop_row is not None else int(worksheet.max_row)
    if end_row < start_row:
        return None
    return start_row, end_row


def _resolve_cprs_ch_metric_row_bounds_from_template() -> tuple[int, int]:
    workbook = load_mosers_template_workbook()
    try:
        if _TARGET_SHEET not in workbook.sheetnames:
            raise ValueError(f"Unable to locate required MOSERS template sheet {_TARGET_SHEET!r}.")
        worksheet = workbook[_TARGET_SHEET]
        return _resolve_cprs_ch_metric_row_bounds(worksheet)
    finally:
        workbook.close()


def _resolve_cprs_ch_metric_row_bounds(worksheet: Worksheet) -> tuple[int, int]:
    _validate_metric_headers_present(worksheet)
    totals_marker_row = _find_marker_row(worksheet=worksheet, marker_text=_CH_TOTALS_MARKER)
    if totals_marker_row is None:
        raise ValueError(
            f"Unable to locate {_CH_TOTALS_MARKER!r} marker in sheet {worksheet.title!r}."
        )
    marker_range = resolve_marker_bound_range(
        worksheet,
        start_marker=_CH_METRIC_START_MARKER,
        end_marker=_CH_METRIC_END_MARKER,
        max_row=totals_marker_row - 1,
    )
    return marker_range.start_row, marker_range.end_row


def _validate_metric_headers_present(worksheet: Worksheet) -> None:
    for aliases in _CH_METRIC_REQUIRED_HEADERS:
        if any(
            _find_marker_row(worksheet=worksheet, marker_text=alias) is not None
            for alias in aliases
        ):
            continue
        joined_aliases = ", ".join(repr(alias) for alias in aliases)
        raise ValueError(
            "Unable to locate expected CPRS-CH metric header "
            f"({joined_aliases}) in sheet {worksheet.title!r}."
        )


def _resolve_metric_target_columns(
    *,
    worksheet: Worksheet,
    metrics: tuple[str, ...],
    section_start_row: int | None = None,
    fallback_columns: dict[str, str] | None = None,
) -> dict[str, str]:
    """Resolve metric write columns by matching configured header aliases."""

    from openpyxl.utils.cell import column_index_from_string, get_column_letter

    resolved: dict[str, str] = {}
    fallback_indexes = {
        metric: column_index_from_string(column)
        for metric, column in (fallback_columns or {}).items()
    }
    for metric in metrics:
        for header_alias in _CH_METRIC_SOURCE_HEADER_ALIASES.get(metric, ()):
            normalized_alias = normalize_template_text(header_alias)
            matching_cells: list[tuple[int, int]] = []
            for row_number in range(1, int(worksheet.max_row) + 1):
                for column_number in range(1, int(worksheet.max_column) + 1):
                    value = worksheet.cell(row=row_number, column=column_number).value
                    if normalize_template_text(value) == normalized_alias:
                        matching_cells.append((row_number, column_number))
            if not matching_cells:
                continue

            if section_start_row is not None:
                candidates = [cell for cell in matching_cells if cell[0] <= section_start_row]
                row_number = (
                    max(candidates, key=lambda cell: cell[0])[0]
                    if candidates
                    else matching_cells[0][0]
                )
            else:
                row_number = matching_cells[0][0]

            for column_number in range(1, int(worksheet.max_column) + 1):
                value = worksheet.cell(row=row_number, column=column_number).value
                if normalize_template_text(value) == normalized_alias:
                    fallback_index = fallback_indexes.get(metric)
                    if fallback_index is not None and abs(column_number - fallback_index) > 2:
                        continue
                    resolved[metric] = get_column_letter(column_number)
                    break
            if metric in resolved:
                break
    return resolved
