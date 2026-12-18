"""Integration-style tests for pipeline orchestration."""

from __future__ import annotations

import calendar
import csv
import hashlib
import json
import math
import os
import platform
import re
import shutil
import sys
import types
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, cast

import pytest

import counter_risk.pipeline.run as run_module
from counter_risk.config import ReconciliationConfig, WorkflowConfig
from counter_risk.mosers.workbook_generation import MosersLayoutOverflow
from counter_risk.parsers import parse_fcm_totals, parse_futures_detail
from counter_risk.pipeline.data_quality import MOSERS_LAYOUT_OVERFLOW, build_data_quality
from counter_risk.pipeline.parsing_types import UnmappedCounterpartyError
from counter_risk.pipeline.run import run_pipeline


@pytest.mark.parametrize(
    "value",
    [None, "invalid", "", [], float("nan"), float("inf"), float("-inf"), "NaN", "1e309", 10**400],
)
def test_row_numeric_value_uses_later_finite_alias(value: Any) -> None:
    assert (
        run_module._row_numeric_value(
            {"cash": value, "Cash": 120.0}, aliases=("missing", "cash", "Cash")
        )
        == 120.0
    )


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), float("-inf"), "NaN", "inf", "-inf", "1e309", 10**400]
)
def test_row_numeric_value_defaults_when_no_finite_alias(value: Any) -> None:
    assert (
        run_module._row_numeric_value(
            {"cash": value, "Cash": "invalid"}, aliases=("cash", "Cash", "missing")
        )
        == 0.0
    )


@pytest.mark.parametrize("value", [0.0, -7.25, "12.5"])
def test_row_numeric_value_preserves_first_finite_alias(value: Any) -> None:
    assert run_module._row_numeric_value(
        {"cash": value, "Cash": 120.0}, aliases=("cash", "Cash")
    ) == float(value)


def test_row_numeric_value_defaults_for_missing_aliases() -> None:
    assert run_module._row_numeric_value({}, aliases=("cash", "Cash")) == 0.0


class _FakeDataFrame:
    def __init__(
        self,
        records: list[dict[str, Any]] | None = None,
        columns: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self._rows = [dict(row) for row in (records or [])]
        if columns is not None:
            self.columns: list[str] = list(columns)
        elif self._rows:
            self.columns = list(self._rows[0].keys())
        else:
            self.columns = []

    @property
    def empty(self) -> bool:
        return len(self._rows) == 0

    @property
    def loc(self) -> _LocIndexer:
        return _LocIndexer(self)

    def __setitem__(self, key: str, value: Any) -> None:
        if key not in self.columns:
            self.columns.append(key)
        if isinstance(value, (list, tuple)) and len(value) == len(self._rows):
            for row, item in zip(self._rows, value, strict=True):
                row[key] = item
            return
        for row in self._rows:
            row[key] = value

    def astype(self, dtypes: dict[str, str]) -> _FakeDataFrame:
        for row in self._rows:
            for column, dtype in dtypes.items():
                if column not in row:
                    continue
                if dtype == "float64":
                    row[column] = float(row[column])
                elif dtype == "int64":
                    row[column] = int(row[column])
                elif dtype == "string":
                    row[column] = str(row[column])
        return self

    def to_dict(self, orient: str = "records") -> list[dict[str, Any]]:
        if orient != "records":
            raise ValueError("Only orient='records' is supported")
        return [dict(row) for row in self._rows]


class _LocIndexer:
    def __init__(self, frame: _FakeDataFrame) -> None:
        self._frame = frame

    def __getitem__(self, key: tuple[slice, list[str]]) -> _FakeDataFrame:
        _rows_slice, columns = key
        records = [{column: row.get(column) for column in columns} for row in self._frame._rows]
        return _FakeDataFrame(records=records, columns=columns)


class _FakeCell:
    def __init__(self, value: Any = None) -> None:
        self.value = value
        self.number_format = "0"
        # Minimal openpyxl Cell surface touched by appended-row presentation
        # copying. has_style is False because a bare fake genuinely carries no
        # style, so the copy is skipped here; the copy itself is covered against a
        # real openpyxl worksheet in
        # test_copy_row_presentation_carries_formats_to_appended_row.
        self.has_style = False
        self.font = None
        self.fill = None
        self.border = None
        self.alignment = None


class _FakeWorksheet:
    def __init__(self, title: str) -> None:
        self.title = title
        self.max_row = 1
        self.max_column = 1
        self._cells: dict[tuple[int, int], _FakeCell] = {}

    def cell(self, row: int, column: int) -> _FakeCell:
        self.max_row = max(self.max_row, row)
        self.max_column = max(self.max_column, column)
        key = (row, column)
        if key not in self._cells:
            self._cells[key] = _FakeCell()
        return self._cells[key]

    def set_value(self, row: int, column: int, value: Any) -> None:
        self.cell(row=row, column=column).value = value

    def delete_rows(self, idx: int, amount: int = 1) -> None:
        remaining: dict[tuple[int, int], _FakeCell] = {}
        for (row, column), cell in self._cells.items():
            if row < idx:
                remaining[(row, column)] = cell
            elif row >= idx + amount:
                remaining[(row - amount, column)] = cell
        self._cells = remaining
        self.max_row = max(self.max_row - amount, 0)


class _FakeWorkbook:
    def __init__(self, sheets: dict[str, _FakeWorksheet]) -> None:
        self._sheets = dict(sheets)
        self.sheetnames = list(sheets)
        self.saved_paths: list[Path] = []
        self.closed = False

    @property
    def active(self) -> _FakeWorksheet:
        return self._sheets[self.sheetnames[0]]

    def __getitem__(self, item: str) -> _FakeWorksheet:
        return self._sheets[item]

    def save(self, path: Path) -> None:
        self.saved_paths.append(path)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_pandas(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_module = types.SimpleNamespace(DataFrame=_FakeDataFrame)
    monkeypatch.setitem(sys.modules, "pandas", fake_module)


@pytest.fixture(autouse=True)
def patch_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("counter_risk.pipeline.run._resolve_repo_root", lambda: tmp_path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _minimal_parsed_by_variant() -> dict[str, dict[str, _FakeDataFrame]]:
    totals = _FakeDataFrame(
        records=[{"counterparty": "Counterparty A", "Notional": 1.0, "NotionalChange": 0.5}]
    )
    futures = _FakeDataFrame(
        records=[
            {
                "account": "account-a",
                "description": "desc",
                "class": "class-a",
                "fcm": "fcm-a",
                "clearing_house": "ch-a",
                "notional": 1.0,
            }
        ]
    )
    cprs_ch = _FakeDataFrame(
        records=[{"Segment": "totals", "Counterparty": "Counterparty A", "Notional": 1.0}]
    )
    return {
        "all_programs": {"totals": totals, "futures": futures, "cprs_ch": cprs_ch},
        "ex_trend": {"totals": totals, "futures": futures, "cprs_ch": cprs_ch},
        "trend": {"totals": totals, "futures": futures, "cprs_ch": cprs_ch},
    }


def _with_cprs_ch(parsed: dict[str, Any]) -> dict[str, Any]:
    """Fill in the minimal CPRS-CH section that parsing now requires.

    Every variant's parsed payload must carry a ``cprs_ch`` section -- the
    historical append and the reconciliation checks both read it. These tests
    predate that contract and stub only totals/futures, so add a one-row section
    here instead of restating it in each payload.
    """
    for sections in parsed.values():
        sections.setdefault(
            "cprs_ch",
            _FakeDataFrame(records=[{"Segment": "totals", "Counterparty": "A", "Notional": 1.0}]),
        )
    return parsed


def _use_limit_config_path(monkeypatch: pytest.MonkeyPatch, limits_path: Path) -> None:
    original_resolve_runtime_path = run_module.resolve_runtime_path

    def _resolve_runtime_path(path: str | Path) -> Path:
        path_obj = Path(path)
        if path_obj.as_posix().lstrip("./").endswith("config/limits.yml"):
            return limits_path
        return original_resolve_runtime_path(path)

    monkeypatch.setattr(run_module, "resolve_runtime_path", _resolve_runtime_path)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (float("nan"), 0.0),
        (float("inf"), 0.0),
        (-float("inf"), 0.0),
        ("NaN", 0.0),
        ("Inf", 0.0),
        ("-Inf", 0.0),
        (None, 0.0),
        ("", 0.0),
        ("invalid", 0.0),
        (0, 0.0),
        ("12.5", 12.5),
        (-3.25, -3.25),
    ],
)
def test_exposure_builders_coerce_finite_notionals(value: Any, expected: float) -> None:
    # Keep the workbook columns independent of the implementation's class list so
    # removing a supported segment cannot silently reduce regression coverage.
    asset_classes = ("TIPS", "Treasury", "Equity", "Commodity", "Currency")
    parsed = {
        "all_programs": {
            "totals": [
                {
                    "counterparty": " Alpha ",
                    "Notional": value,
                    **dict.fromkeys(asset_classes, value),
                }
            ],
            "futures": [{"fcm": "FCM A", "class": "Rates", "notional": value}],
        }
    }

    concentration = run_module._build_concentration_exposure_rows(parsed)
    assert concentration == [
        {
            "variant": "all_programs",
            "segment": segment,
            "counterparty": "Alpha",
            "canonical_key": "Alpha",
            "notional": expected,
        }
        for segment in (*asset_classes, "total")
    ]
    limits = run_module._build_limit_exposure_rows(parsed)
    assert len(limits) == 2
    counterparty_row = next(row for row in limits if row.get("counterparty") == "Alpha")
    futures_row = next(row for row in limits if row.get("fcm") == "FCM A")
    assert futures_row["segment"] == "Rates"
    assert all(row["variant"] == "all_programs" for row in limits)
    assert counterparty_row["notional"] == futures_row["notional"] == expected
    assert all(math.isfinite(row["notional"]) for row in [*concentration, *limits])


def test_exposure_builders_default_missing_notionals_to_zero() -> None:
    parsed = {
        "all_programs": {
            "totals": [{"counterparty": "Alpha"}, {"counterparty": " "}],
            "futures": [{"fcm": "FCM A"}, {}],
        }
    }

    assert run_module._build_concentration_exposure_rows(parsed) == [
        {
            "variant": "all_programs",
            "segment": "total",
            "counterparty": "Alpha",
            "canonical_key": "Alpha",
            "notional": 0.0,
        }
    ]
    limits = run_module._build_limit_exposure_rows(parsed)
    assert len(limits) == 2
    counterparty_row = next(row for row in limits if row.get("counterparty") == "Alpha")
    futures_row = next(row for row in limits if row.get("fcm") == "FCM A")
    assert counterparty_row["notional"] == futures_row["notional"] == 0.0


def test_concentration_includes_group_name_only_counterparty_rows() -> None:
    parsed = {
        "all_programs": {
            "totals": [
                {"group_type": "counterparty", "group_name": " Alpha ", "Notional": 100.0},
                {"counterparty": "Beta", "Notional": 50.0},
                {"group_type": "sector", "group_name": "Equity", "Notional": 150.0},
            ]
        }
    }

    assert run_module._build_concentration_exposure_rows(parsed) == [
        {
            "variant": "all_programs",
            "segment": "total",
            "counterparty": "Alpha",
            "canonical_key": "Alpha",
            "notional": 100.0,
        },
        {
            "variant": "all_programs",
            "segment": "total",
            "counterparty": "Beta",
            "canonical_key": "Beta",
            "notional": 50.0,
        },
    ]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), "NaN", "Inf", "-Inf"])
@pytest.mark.parametrize("include_finite", [False, True])
def test_concentration_metrics_write_finite_values(
    tmp_path: Path, value: Any, include_finite: bool
) -> None:
    totals = [{"counterparty": "Invalid", "Notional": value, "Equity": value}]
    if include_finite:
        totals.extend(
            [
                {"counterparty": "Alpha", "Notional": 3.0, "Equity": 3.0},
                {"counterparty": "Beta", "Notional": 1.0, "Equity": 1.0},
            ]
        )
    records = run_module._compute_and_write_concentration_metrics(
        parsed_by_variant={"all_programs": {"totals": totals}}, run_dir=tmp_path
    )

    with (tmp_path / "concentration_metrics.csv").open(newline="", encoding="utf-8") as source:
        written = list(csv.DictReader(source))
    for rows in (records, written):
        assert len(rows) == 2
        assert {row["segment"] for row in rows} == {"Equity", "total"}
        for row in rows:
            for metric, expected in (
                ("top5_share", 1.0 if include_finite else 0.0),
                ("top10_share", 1.0 if include_finite else 0.0),
                ("hhi", 0.625 if include_finite else 0.0),
            ):
                actual = float(row[metric])
                assert math.isfinite(actual)
                assert actual == pytest.approx(expected)


@pytest.mark.slow
def test_concentration_alias_parser_csv_manifest_ppt(
    tmp_path: Path, registered_alias_workbook: Path
) -> None:
    from pptx import Presentation

    from counter_risk.pipeline.manifest import ManifestBuilder
    from counter_risk.ppt.concentration_table import append_concentration_table_slide

    totals = parse_fcm_totals(registered_alias_workbook)
    assert totals["counterparty"].tolist() == ["Citibank", "Citigroup"]
    records = run_module._compute_and_write_concentration_metrics(
        parsed_by_variant={"all_programs": {"totals": totals}}, run_dir=tmp_path
    )
    csv_path = tmp_path / "concentration_metrics.csv"
    with csv_path.open(newline="", encoding="utf-8") as source:
        csv_rows = list(csv.DictReader(source))
    assert len(records) == len(csv_rows) == 6
    for record, csv_row in zip(records, csv_rows, strict=True):
        expected = 1.0 if record["segment"] in {"Equity", "total"} else 0.0
        for metric in ("top5_share", "top10_share", "hhi"):
            assert record[metric] == pytest.approx(expected)
            assert float(csv_row[metric]) == pytest.approx(expected)
    deck_path = tmp_path / "concentration.pptx"
    Presentation().save(deck_path)
    append_concentration_table_slide(deck_path, records)
    table = next(
        shape.table for shape in Presentation(deck_path).slides[-1].shapes if shape.has_table
    )
    for index, record in enumerate(records, start=1):
        assert table.cell(index, 2).text == f"{record['top5_share']:.2%}"
        assert table.cell(index, 3).text == f"{record['top10_share']:.2%}"
        assert table.cell(index, 4).text == f"{record['hhi']:.4f}"
    builder = ManifestBuilder(
        config=_minimal_workflow_config(tmp_path),
        as_of_date=date(2025, 12, 31),
        run_date=date(2026, 1, 2),
    )
    manifest = builder.build(
        run_dir=tmp_path,
        input_hashes={},
        output_paths=[csv_path, deck_path],
        top_exposures={},
        top_changes_per_variant={},
        warnings=[],
        concentration_metrics=records,
    )
    manifest_path = builder.write(run_dir=tmp_path, manifest=manifest)
    assert json.loads(manifest_path.read_text())["concentration_metrics"] == records


def test_limit_exposure_rows_scope_clearing_house_percent_to_futures_rows() -> None:
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "Alpha",
                        "Notional": 600.0,
                        "NotionalChange": 0.0,
                    },
                    {
                        "counterparty": "Beta",
                        "Notional": 400.0,
                        "NotionalChange": 0.0,
                    },
                ]
            ),
            "futures": _FakeDataFrame(
                records=[
                    {
                        "account": "acct-1",
                        "description": "desc",
                        "class": "Rates",
                        "fcm": "fcm-a",
                        "clearing_house": "CME",
                        "notional": 40.0,
                    },
                    {
                        "account": "acct-2",
                        "description": "desc",
                        "class": "Credit",
                        "fcm": "fcm-b",
                        "clearing_house": "ICE",
                        "notional": 60.0,
                    },
                ]
            ),
        }
    }
    exposure_rows = run_module._build_limit_exposure_rows(parsed_by_variant)

    breaches = run_module.check_limits(
        exposure_rows,
        {
            "schema_version": 1,
            "limits": [
                {
                    "entity_type": "clearing_house",
                    "entity_name": "CME",
                    "limit_value": 0.35,
                    "limit_kind": "percent_of_total",
                }
            ],
        },
    )
    records = breaches.to_dict(orient="records") if hasattr(breaches, "to_dict") else breaches

    assert len(records) == 1
    assert records[0]["entity_type"] == "clearing_house"
    assert records[0]["entity_name"] == "cme"
    assert records[0]["actual_value"] == pytest.approx(0.4)


def _minimal_workflow_config(
    tmp_path: Path, *, fail_policy: Literal["warn", "strict"] = "warn"
) -> WorkflowConfig:
    return WorkflowConfig(
        as_of_date=date(2025, 12, 31),
        output_root=tmp_path / "runs",
        reconciliation=ReconciliationConfig(fail_policy=fail_policy),
        mosers_all_programs_xlsx=tmp_path / "all.xlsx",
        mosers_ex_trend_xlsx=tmp_path / "ex.xlsx",
        mosers_trend_xlsx=tmp_path / "trend.xlsx",
        hist_all_programs_3yr_xlsx=tmp_path / "hist-all.xlsx",
        hist_ex_llc_3yr_xlsx=tmp_path / "hist-ex.xlsx",
        hist_llc_3yr_xlsx=tmp_path / "hist-trend.xlsx",
        monthly_pptx=tmp_path / "monthly.pptx",
    )


def test_write_langsmith_fleet_artifact_adds_dashboard_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PR_NUMBER", "802")
    run_dir = tmp_path / "2025-12-31"
    run_dir.mkdir()
    manifest_path = run_dir / "manifest.json"
    manifest_path.write_text("{}", encoding="utf-8")

    artifact_path = run_module._write_langsmith_fleet_artifact(
        run_dir=run_dir,
        as_of_date=date(2025, 12, 31),
        output_paths=[manifest_path],
        warnings=[],
        concentration_metrics_records=[{"rank": 1}],
        risk_proxy_summary={"status": "available"},
        limit_breach_summary={"breach_count": 1, "max_severity": "fail"},
        workflow_trace_events=[
            {"stage": "data-quality-summary", "status": "success", "latency_ms": 12},
            {"stage": "concentration-metrics", "status": "success", "latency_ms": 25},
            {"stage": "risk-proxy-outputs", "status": "success", "latency_ms": 14},
            {"stage": "limit-monitoring", "status": "success", "latency_ms": 8},
            {"stage": "report-generation", "status": "success", "latency_ms": 30},
        ],
    )

    records = [
        json.loads(line) for line in artifact_path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert artifact_path == run_dir / "langsmith-fleet.ndjson"
    assert len(records) == 5
    assert {record["operation"] for record in records} == {
        "data-quality",
        "risk-proxy",
        "concentration-metrics",
        "limit-monitoring",
        "report-generation",
    }
    assert all(record["domain"]["as_of_date"] == "2025-12-31" for record in records)
    assert all(record["domain"]["scenario"] == "monthly-risk-report" for record in records)
    assert all(record["as_of_date"] == "2025-12-31" for record in records)
    assert all(record["scenario"] == "monthly-risk-report" for record in records)
    assert all(record["domain"]["limit_breach_count"] == 1 for record in records)
    assert all(record["domain"]["limit_scope"] == "all-configured-limits" for record in records)
    assert all(record["domain"]["risk_proxy_status"] == "success" for record in records)
    assert all(record["domain"]["risk_proxy_available"] is True for record in records)
    assert all(record["domain"]["concentration_metric_available"] is True for record in records)
    assert all(record["domain"]["concentration_metric_count"] == 1 for record in records)
    assert all(
        record["domain"]["report_artifacts"] == ["artifact:manifest.json"] for record in records
    )
    assert all(len(record["domain"]["workflow_trace_events"]) == 5 for record in records)
    assert {event["stage"] for event in records[0]["domain"]["workflow_trace_events"]} == {
        "data-quality-summary",
        "concentration-metrics",
        "risk-proxy-outputs",
        "limit-monitoring",
        "report-generation",
    }
    assert all(record["error_category"] == "none" for record in records)
    assert all(record["provider"] is None for record in records)
    assert all(record["model"] is None for record in records)
    assert all(record["trace_id"] is None for record in records)
    assert all(record["trace_url"] is None for record in records)
    assert all(record["latency_ms"] is None for record in records)
    assert all(record["github_pr"] == "802" for record in records)
    assert all(record["domain"]["shared_metadata"]["run_id"] == "2025-12-31" for record in records)
    assert all(
        record["domain"]["shared_metadata"]["status"] in {"success", "no_secret", "skipped"}
        for record in records
    )
    limit_record = next(record for record in records if record["operation"] == "limit-monitoring")
    assert limit_record["domain"]["limit_max_severity"] == "fail"
    assert limit_record["domain"]["limit_warning_breach_count"] == 0
    assert limit_record["domain"]["limit_fail_breach_count"] == 0
    assert records[-1]["domain"]["report_artifacts"] == ["artifact:manifest.json"]
    ci_artifact_path = _write_ci_langsmith_fleet_artifact(records, root=tmp_path)
    if ci_artifact_path is not None:
        assert ci_artifact_path.exists()
        assert len(ci_artifact_path.read_text(encoding="utf-8").splitlines()) == len(records)


def test_ci_langsmith_fleet_artifact_writer_uses_canonical_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    run_dir = tmp_path / "2025-12-31"
    run_dir.mkdir()
    source_artifact_path = run_module._write_langsmith_fleet_artifact(
        run_dir=run_dir,
        as_of_date=date(2025, 12, 31),
        output_paths=[],
        warnings=[],
        concentration_metrics_records=[],
        risk_proxy_summary={},
        limit_breach_summary={},
    )
    records = [
        json.loads(line)
        for line in source_artifact_path.read_text(encoding="utf-8").splitlines()
        if line
    ]

    artifact_path = _write_ci_langsmith_fleet_artifact(records, root=tmp_path)

    assert (
        artifact_path
        == tmp_path / "artifacts" / "langsmith" / run_module.LANGSMITH_FLEET_ARTIFACT_NAME
    )
    assert len(artifact_path.read_text(encoding="utf-8").splitlines()) == len(records)


def test_ci_pr_number_uses_pull_request_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PR_NUMBER", raising=False)
    monkeypatch.setenv("GITHUB_REF", "refs/pull/619/merge")

    assert _ci_pr_number() == "619"


def test_write_langsmith_fleet_artifact_captures_shared_context_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "2025-12-31"
    run_dir.mkdir()
    monkeypatch.setenv("LANGCHAIN_PROVIDER", "openai")
    monkeypatch.setenv("LANGCHAIN_MODEL", "gpt-5")
    monkeypatch.setenv("LANGSMITH_TRACE_ID", "trace-123")
    monkeypatch.setenv("LANGSMITH_TRACE_URL", "https://smith.langchain.com/r/trace-123")
    monkeypatch.setenv("LANGSMITH_TRACE_LATENCY_MS", "4321")
    monkeypatch.setenv("LANGSMITH_ERROR_CATEGORY", "upstream_timeout")

    artifact_path = run_module._write_langsmith_fleet_artifact(
        run_dir=run_dir,
        as_of_date=date(2025, 12, 31),
        output_paths=[],
        warnings=[],
        concentration_metrics_records=[],
        risk_proxy_summary={},
        limit_breach_summary={},
    )
    records = [
        json.loads(line) for line in artifact_path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert all(record["provider"] == "openai" for record in records)
    assert all(record["model"] == "gpt-5" for record in records)
    assert all(record["trace_id"] == "trace-123" for record in records)
    assert all(
        record["trace_url"] == "https://smith.langchain.com/r/trace-123" for record in records
    )
    assert all(record["latency_ms"] == 4321 for record in records)
    assert all(record["error_category"] == "upstream_timeout" for record in records)
    assert all(record["domain"]["shared_metadata"]["provider"] == "openai" for record in records)
    assert all(record["domain"]["shared_metadata"]["model"] == "gpt-5" for record in records)


def test_write_langsmith_fleet_artifact_derives_limit_severity_from_counts(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "2025-12-31"
    run_dir.mkdir()

    artifact_path = run_module._write_langsmith_fleet_artifact(
        run_dir=run_dir,
        as_of_date=date(2025, 12, 31),
        output_paths=[],
        warnings=[],
        concentration_metrics_records=[],
        risk_proxy_summary={},
        limit_breach_summary={
            "breach_count": 2,
            "warning_breach_count": 1,
            "fail_breach_count": 1,
        },
    )

    records = [
        json.loads(line) for line in artifact_path.read_text(encoding="utf-8").splitlines() if line
    ]
    limit_record = next(record for record in records if record["operation"] == "limit-monitoring")
    assert limit_record["domain"]["limit_max_severity"] == "fail"
    assert limit_record["domain"]["limit_warning_breach_count"] == 1
    assert limit_record["domain"]["limit_fail_breach_count"] == 1


@pytest.mark.parametrize(
    ("cash_name", "names"),
    [
        ("CIBC", ("CIBC",)),
        ("CIBC", ("CIBC", "CIBC")),
        ("CIBC", ("CIBC", " CIBC ")),
        ("Citibank", ("Citigroup", " Citibank ", "Citibank")),
        ("CIBC", ()),
    ],
)
def test_authoritative_repo_cash_collapses_duplicates_before_historical_aggregation(
    cash_name: str,
    names: tuple[str, ...],
) -> None:
    """Authoritative 100 replaces all normalized Repo cash, never leaving 120."""
    unrelated = [
        {"Segment": "bilateral", "Counterparty": "CIBC", "Cash": 7.0},
        {"Segment": "repo", "Counterparty": "ASL", "Cash": 3.0},
        {"Segment": "repo", "Counterparty": "ASL", "Cash": 4.0},
        {"Segment": "repo", "Counterparty": "", "Cash": 5.0},
    ]
    original = [
        {"Segment": " Repo ", "Counterparty": name, "Cash": 10.0 * (i + 1), "TIPS": 9.0}
        for i, name in enumerate(names)
    ]
    # Interleave unrelated records to exercise stable preservation of all segments.
    original = original[:1] + unrelated + original[1:]
    before = [dict(row) for row in original]
    result = run_module._inject_repo_cash_into_cprs_ch(original, {cash_name: 100.0})
    assert original == before
    key = run_module._normalize_series_label_for_matching(cash_name)
    repo_rows = [row for row in result if str(row["Segment"]).strip().lower() == "repo"]
    totals = run_module._aggregate_cprs_ch_series_totals(records=repo_rows, value_column="Cash")
    assert totals[key] == pytest.approx(100.0)
    matching = [
        row
        for row in repo_rows
        if run_module._normalize_series_label_for_matching(str(row["Counterparty"])) == key
    ]
    assert len(matching) == 1
    if names:
        assert matching[0] == {**before[0], "Cash": 100.0}
    else:
        assert matching[0]["Notional"] == 100.0
    assert [row for row in result if row not in matching] == unrelated
    repeated = run_module._inject_repo_cash_into_cprs_ch(result, {f" {cash_name} ": 100.0})
    assert repeated == result
    assert run_module._inject_repo_cash_into_cprs_ch(original, {}) == original


def test_authoritative_repo_cash_normalizes_new_mapping_aliases() -> None:
    result = run_module._inject_repo_cash_into_cprs_ch(
        [], {"Citibank": 10.0, "Citigroup": 100.0, "ASL": 50.0}
    )
    totals = run_module._aggregate_cprs_ch_series_totals(records=result, value_column="Cash")
    assert totals[run_module._normalize_series_label_for_matching("Citibank")] == 100.0
    assert totals[run_module._normalize_series_label_for_matching("ASL")] == 50.0
    assert len(result) == 2
    assert (
        run_module._inject_repo_cash_into_cprs_ch(result, {"Citibank": 100.0, "ASL": 50.0})
        == result
    )


def test_apply_daily_holdings_repo_cash_updates_all_programs_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={"daily_holdings_pdf": tmp_path / "daily-holdings.pdf"}
    )
    parsed_by_variant: dict[str, dict[str, Any]] = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "CIBC",
                        "TIPS": 0.0,
                        "Treasury": 0.0,
                        "Equity": 10.0,
                        "Commodity": 0.0,
                        "Currency": 0.0,
                        "Notional": 10.0,
                        "NotionalChange": 1.0,
                    }
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        }
    }
    warnings: list[str] = []

    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", lambda _: {"CIBC": 2.0, "ASL": 3.0})

    run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
        as_of_date=date(2025, 12, 31),
    )

    totals_records = parsed_by_variant["all_programs"]["totals"].to_dict(orient="records")
    by_counterparty = {row["counterparty"]: row for row in totals_records}
    assert float(by_counterparty["CIBC"]["Cash"]) == pytest.approx(2.0)
    assert float(by_counterparty["CIBC"]["Notional"]) == pytest.approx(12.0)
    assert float(by_counterparty["ASL"]["Cash"]) == pytest.approx(3.0)
    assert float(by_counterparty["ASL"]["Notional"]) == pytest.approx(3.0)
    assert any("Applied Repo Cash values to all_programs totals" in warning for warning in warnings)


def test_apply_daily_holdings_repo_cash_noop_when_daily_holdings_not_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path).model_copy(update={"daily_holdings_pdf": None})
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    def _unexpected_call(_: Path) -> dict[str, float]:
        raise AssertionError("parse_daily_holdings_pdf should not be called")

    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", _unexpected_call)

    run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
        as_of_date=date(2025, 12, 31),
    )

    assert any("Repo Cash source is not configured" in warning for warning in warnings)


def test_apply_daily_holdings_repo_cash_prefers_structured_source_over_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    structured_source = tmp_path / "repo_cash.csv"
    structured_source.write_text(
        "\n".join(
            [
                "counterparty,cash_value",
                "CIBC,7.0",
                "ASL,1.0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={
            "daily_holdings_pdf": tmp_path / "daily-holdings.pdf",
            "cash_source_path": structured_source,
        }
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    def _unexpected_pdf_call(_: Path) -> dict[str, float]:
        raise AssertionError("PDF parser should not be called when structured source is provided.")

    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", _unexpected_pdf_call)

    run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
        as_of_date=date(2025, 12, 31),
    )

    totals_records = parsed_by_variant["all_programs"]["totals"].to_dict(orient="records")
    by_counterparty = {row["counterparty"]: row for row in totals_records}
    assert float(by_counterparty["CIBC"]["Cash"]) == pytest.approx(7.0)
    assert float(by_counterparty["ASL"]["Cash"]) == pytest.approx(1.0)
    assert any("Repo Cash source used: csv:" in warning for warning in warnings)


def test_apply_daily_holdings_repo_cash_applies_overrides_from_default_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overrides_path = tmp_path / "cash_overrides_2025-12-31.csv"
    overrides_path.write_text(
        "\n".join(
            [
                "counterparty,cash_value,note",
                "CIBC,9.0,manual correction",
                "ASL,3.0,new row",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={"daily_holdings_pdf": tmp_path / "daily-holdings.pdf"}
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", lambda _: {"CIBC": 2.0})

    run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
        as_of_date=date(2025, 12, 31),
    )

    totals_records = parsed_by_variant["all_programs"]["totals"].to_dict(orient="records")
    by_counterparty = {row["counterparty"]: row for row in totals_records}
    assert float(by_counterparty["CIBC"]["Cash"]) == pytest.approx(9.0)
    assert float(by_counterparty["ASL"]["Cash"]) == pytest.approx(3.0)
    assert any(str(overrides_path) in warning for warning in warnings)


def test_apply_daily_holdings_repo_cash_counts_distinct_applied_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overrides_path = tmp_path / "cash_overrides_2025-12-31.csv"
    overrides_path.write_text(
        "\n".join(
            [
                "counterparty,cash_value,note",
                "CIBC,8.0,initial correction",
                "CIBC,9.0,latest correction",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={"daily_holdings_pdf": tmp_path / "daily-holdings.pdf"}
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", lambda _: {"CIBC": 2.0})

    summary = run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
        as_of_date=date(2025, 12, 31),
    )

    totals_records = parsed_by_variant["all_programs"]["totals"].to_dict(orient="records")
    by_counterparty = {row["counterparty"]: row for row in totals_records}
    assert float(by_counterparty["CIBC"]["Cash"]) == pytest.approx(9.0)
    assert summary["applied_override_count"] == 1
    assert summary["raw_override_row_count"] == 2


def test_apply_daily_holdings_repo_cash_resolves_default_overrides_from_config_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    overrides_path = config_dir / "cash_overrides_2025-12-31.csv"
    overrides_path.write_text(
        "\n".join(
            [
                "counterparty,cash_value,note",
                "CIBC,8.0,config-dir override",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={"daily_holdings_pdf": tmp_path / "daily-holdings.pdf"}
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    unrelated_cwd = tmp_path / "other-cwd"
    unrelated_cwd.mkdir(parents=True)
    monkeypatch.chdir(unrelated_cwd)
    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", lambda _: {"CIBC": 2.0})

    run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
        as_of_date=date(2025, 12, 31),
        config_dir=config_dir,
    )

    totals_records = parsed_by_variant["all_programs"]["totals"].to_dict(orient="records")
    by_counterparty = {row["counterparty"]: row for row in totals_records}
    assert float(by_counterparty["CIBC"]["Cash"]) == pytest.approx(8.0)
    assert any(str(overrides_path) in warning for warning in warnings)


def test_apply_daily_holdings_repo_cash_strict_policy_raises_for_missing_required_counterparties(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path, fail_policy="strict").model_copy(
        update={
            "daily_holdings_pdf": tmp_path / "daily-holdings.pdf",
            "required_repo_counterparties": ("CIBC", "ASL"),
        }
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", lambda _: {"CIBC": 2.0})

    with pytest.raises(ValueError, match="missing required counterparties"):
        run_module._apply_daily_holdings_repo_cash(
            config=config,
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
            as_of_date=date(2025, 12, 31),
        )


def test_daily_holdings_repo_cash_flows_into_all_programs_dropin_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={
            "daily_holdings_pdf": tmp_path / "daily-holdings.pdf",
            "dropin_all_programs_template_xlsx": tmp_path / "dropin-template.xlsx",
            "enable_ppt_output": False,
        }
    )
    daily_holdings_pdf = config.daily_holdings_pdf
    dropin_template = config.dropin_all_programs_template_xlsx
    assert daily_holdings_pdf is not None
    assert dropin_template is not None
    daily_holdings_pdf.write_bytes(b"%PDF-1.4\n%fixture")
    dropin_template.write_bytes(b"placeholder")
    for source_path in (
        config.mosers_all_programs_xlsx,
        config.mosers_ex_trend_xlsx,
        config.mosers_trend_xlsx,
    ):
        assert source_path is not None
        source_path.write_text("fixture", encoding="utf-8")

    parsed_by_variant: dict[str, dict[str, Any]] = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "CIBC",
                        "TIPS": 0.0,
                        "Treasury": 0.0,
                        "Equity": 10.0,
                        "Commodity": 0.0,
                        "Currency": 0.0,
                        "Notional": 10.0,
                        "NotionalChange": 1.0,
                    }
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        }
    }
    observed: dict[str, Any] = {}
    warnings: list[str] = []
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)

    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", lambda _: {"CIBC": 2.0, "ASL": 3.0})

    def _fake_fill_dropin_template(
        template_path: Path,
        exposures_df: Any,
        breakdown: Any,
        *,
        output_path: Path,
        repo_cash_by_counterparty: Any | None = None,
    ) -> Path:
        _ = (template_path, breakdown, repo_cash_by_counterparty)
        observed["exposures"] = exposures_df
        output_path.write_bytes(b"filled-dropin")
        return output_path

    monkeypatch.setattr(run_module, "fill_dropin_template", _fake_fill_dropin_template)

    run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
        as_of_date=date(2025, 12, 31),
    )

    run_module._write_outputs(
        run_dir=run_dir,
        config=config,
        as_of_date=date(2025, 12, 31),
        warnings=warnings,
        parsed_by_variant=parsed_by_variant,
    )

    dropin_rows = cast(list[dict[str, Any]], observed["exposures"])
    by_counterparty = {row["counterparty"]: row for row in dropin_rows}
    assert float(by_counterparty["CIBC"]["Cash"]) == pytest.approx(2.0)
    assert float(by_counterparty["CIBC"]["Notional"]) == pytest.approx(12.0)
    assert float(by_counterparty["ASL"]["Cash"]) == pytest.approx(3.0)
    assert float(by_counterparty["ASL"]["Notional"]) == pytest.approx(3.0)


def test_load_repo_cash_warns_when_total_below_minimum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={
            "daily_holdings_pdf": tmp_path / "daily-holdings.pdf",
            "cash_total_min": 100.0,
        }
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", lambda _: {"CIBC": 2.0})

    summary = run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert any("below configured minimum" in w for w in warnings)
    findings = summary.get("reconciliation_findings", [])
    assert any(f.get("code") == "cash_total_below_minimum" for f in findings)
    assert all(
        f.get("severity") == "warn" for f in findings if f.get("code") == "cash_total_below_minimum"
    )


def test_load_repo_cash_strict_raises_when_total_above_maximum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path, fail_policy="strict").model_copy(
        update={
            "daily_holdings_pdf": tmp_path / "daily-holdings.pdf",
            "cash_total_max": 1.0,
        }
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    monkeypatch.setattr(run_module, "parse_daily_holdings_pdf", lambda _: {"CIBC": 99.0})

    with pytest.raises(ValueError, match="exceeds configured maximum"):
        run_module._apply_daily_holdings_repo_cash(
            config=config,
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
        )


def test_load_repo_cash_warns_for_duplicate_counterparty_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    structured_source = tmp_path / "repo_cash.csv"
    structured_source.write_text(
        "counterparty,cash_value\nCIBC,5.0\nCIBC,3.0\nASL,2.0\n",
        encoding="utf-8",
    )
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={"cash_source_type": "csv", "cash_source_path": structured_source}
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    summary = run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert any("duplicate counterparty names" in w for w in warnings)
    findings = summary.get("reconciliation_findings", [])
    assert any(f.get("code") == "duplicate_counterparty_names" for f in findings)
    assert summary.get("duplicate_counterparty_names") == ["CIBC"]


def test_load_repo_cash_warns_for_orphan_override_counterparties(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    structured_source = tmp_path / "repo_cash.csv"
    structured_source.write_text(
        "counterparty,cash_value\nCIBC,5.0\n",
        encoding="utf-8",
    )
    overrides_path = tmp_path / "cash_overrides_2025-12-31.csv"
    overrides_path.write_text(
        "counterparty,cash_value,note\nUnknownBank,99.0,stale override\n",
        encoding="utf-8",
    )
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={
            "cash_source_type": "csv",
            "cash_source_path": structured_source,
            "cash_overrides_csv": overrides_path,
        }
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    summary = run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert any("not found in base source" in w for w in warnings)
    findings = summary.get("reconciliation_findings", [])
    assert any(f.get("code") == "orphan_override_counterparties" for f in findings)
    assert "UnknownBank" in summary.get("orphan_override_counterparties", [])


def test_load_repo_cash_summary_includes_skipped_reason_when_no_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path).model_copy(
        update={"daily_holdings_pdf": None, "cash_source_type": "none"}
    )
    parsed_by_variant = _minimal_parsed_by_variant()
    warnings: list[str] = []

    summary = run_module._apply_daily_holdings_repo_cash(
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert summary.get("skipped_reason") is not None
    assert "none" in str(summary["skipped_reason"]).lower()


def test_build_missing_inputs_summary_complete_with_single_optional_gap(tmp_path: Path) -> None:
    config = _minimal_workflow_config(tmp_path)
    input_paths = run_module._resolve_input_paths(config)
    for path in input_paths.values():
        path.write_text("fixture", encoding="utf-8")

    summary = run_module._build_missing_inputs_summary(config=config, input_paths=input_paths)

    assert summary["required"] == list(run_module._REQUIRED_INPUT_FIELDS)
    assert summary["missing_required"] == []
    assert summary["optional_missing"] == ["raw_nisa_all_programs_xlsx"]
    assert summary["is_complete"] is True


def test_build_missing_inputs_summary_tracks_missing_required_fields(tmp_path: Path) -> None:
    config = _minimal_workflow_config(tmp_path)
    input_paths = run_module._resolve_input_paths(config)

    summary = run_module._build_missing_inputs_summary(config=config, input_paths=input_paths)

    assert summary["required"] == list(run_module._REQUIRED_INPUT_FIELDS)
    assert summary["missing_required"] == sorted(
        run_module._REQUIRED_INPUT_FIELDS, key=str.casefold
    )
    assert summary["optional_missing"] == [
        "mosers_all_programs_xlsx",
        "raw_nisa_all_programs_xlsx",
    ]
    assert summary["is_complete"] is False


def test_append_missing_inputs_warnings_adds_required_and_optional_messages() -> None:
    warnings: list[str] = []

    run_module._append_missing_inputs_warnings(
        missing_inputs={
            "missing_required": ["monthly_pptx", "hist_llc_3yr_xlsx"],
            "optional_missing": ["raw_nisa_all_programs_xlsx"],
        },
        warnings=warnings,
    )

    assert warnings == [
        "Input validation: missing required inputs (hist_llc_3yr_xlsx, monthly_pptx).",
        "Input validation: optional inputs unavailable (raw_nisa_all_programs_xlsx).",
    ]


def test_append_missing_inputs_warnings_ignores_blank_and_non_string_entries() -> None:
    warnings: list[str] = []

    run_module._append_missing_inputs_warnings(
        missing_inputs={
            "missing_required": ["", "   ", None, 123],
            "optional_missing": [None, "", "mosers_all_programs_xlsx", "  "],
        },
        warnings=warnings,
    )

    assert warnings == ["Input validation: optional inputs unavailable (mosers_all_programs_xlsx)."]


def test_build_parsed_data_by_sheet_uses_historical_sheet_names_without_total_key() -> None:
    parsed_sections = {
        "totals": _FakeDataFrame(
            records=[
                {"counterparty": "Counterparty A", "Notional": 10.0},
                {"counterparty": "Counterparty B", "Notional": 20.0},
            ]
        ),
        "futures": _FakeDataFrame(
            records=[
                {
                    "account": "acct",
                    "description": "desc",
                    "class": "cls",
                    "fcm": "fcm",
                    "clearing_house": "Clearing B",
                    "notional": 5.0,
                }
            ]
        ),
    }
    historical_headers_by_sheet = {
        "Sheet A": ("Counterparty A",),
        "Sheet B": ("Counterparty B", "Clearing B"),
    }

    parsed_data_by_sheet = run_module._build_parsed_data_by_sheet(
        parsed_sections=parsed_sections,
        historical_series_headers_by_sheet=historical_headers_by_sheet,
    )

    assert set(parsed_data_by_sheet) == {"Sheet A", "Sheet B"}
    assert "Total" not in parsed_data_by_sheet
    assert [row["counterparty"] for row in parsed_data_by_sheet["Sheet A"]["totals"]] == [
        "Counterparty A"
    ]
    assert [row["counterparty"] for row in parsed_data_by_sheet["Sheet B"]["totals"]] == [
        "Counterparty B"
    ]
    assert [row["clearing_house"] for row in parsed_data_by_sheet["Sheet B"]["futures"]] == [
        "Clearing B"
    ]


def test_run_reconciliation_checks_reports_gap_only_for_impacted_sheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(records=[{"counterparty": "Counterparty A", "Notional": 1.0}]),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A",), "Sheet B": ("Counterparty B",)},
    )

    run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert any("sheet 'Sheet B'" in warning for warning in warnings)
    assert not any("sheet 'Sheet A'" in warning for warning in warnings)


def test_run_reconciliation_checks_counts_only_rows_tied_to_missing_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Counterparty A", "Notional": 1.0},
                    {"counterparty": "Counterparty B", "Notional": 2.0},
                    {"counterparty": "Counterparty C", "Notional": 3.0},
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A", "Counterparty C")},
    )

    run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    mapping_updates = tmp_path / "NEEDS_MAPPING_UPDATES.txt"
    assert mapping_updates.exists()
    assert "impacted_series_count: 1" in mapping_updates.read_text(encoding="utf-8")
    assert "impacted_rows_count: 1" in mapping_updates.read_text(encoding="utf-8")
    assert any("impacted_series=1" in warning for warning in warnings)
    assert any("impacted_rows=1" in warning for warning in warnings)


def test_write_needs_mapping_updates_renders_unmapped_counterparty_with_canonical_and_action(
    tmp_path: Path,
) -> None:
    output_path = run_module._write_needs_mapping_updates(
        run_dir=tmp_path,
        fail_policy="warn",
        reconciliation_by_variant={
            "all_programs": {
                "missing_series": [
                    {
                        "sheet": "Total",
                        "missing_from_historical_headers": ["Counterparty A"],
                    },
                    {
                        "sheet": "Total",
                        "error_type": "unmapped_counterparty",
                        "raw_counterparties": [" ACME  LTD "],
                        "normalized_counterparties": ["ACME LTD"],
                    },
                ]
            }
        },
        total_gap_count=2,
        impacted_series_count=2,
        impacted_rows_count=1,
        parsed_data_by_sheet_by_variant={
            "all_programs": {
                "Total": {
                    "totals": [
                        {"counterparty": " ACME  LTD ", "Notional": 1.0},
                        {"counterparty": "Counterparty A", "Notional": 2.0},
                    ],
                    "futures": [],
                }
            }
        },
    )

    text = output_path.read_text(encoding="utf-8")
    # Legacy missing_from_historical_headers list line is preserved.
    assert "missing_from_historical_headers=Counterparty A" in text
    # The missing-header label gets a per-label impacted_rows + action line.
    assert 'label "Counterparty A"' in text
    assert "impacted_rows=1" in text
    assert "Add header 'Counterparty A' to the historical workbook for variant all_programs" in text
    # Unmapped counterparty entries now render raw_name, canonical_key, rows, and
    # an actionable maintainer instruction pointing at config/name_registry.yml.
    assert 'unmapped_counterparty raw_name=" ACME  LTD "' in text
    assert 'canonical_key="ACME LTD"' in text
    assert "impacted_rows=1" in text
    assert "config/name_registry.yml" in text


def test_write_needs_mapping_updates_renders_missing_segments_with_action(
    tmp_path: Path,
) -> None:
    output_path = run_module._write_needs_mapping_updates(
        run_dir=tmp_path,
        fail_policy="warn",
        reconciliation_by_variant={
            "all_programs": {
                "missing_series": [],
                "missing_segments": [
                    {
                        "variant": "all_programs",
                        "sheet": "CPRS - CH",
                        "expected_segment_identifiers": ["futures_cdx"],
                    }
                ],
            }
        },
        total_gap_count=1,
        impacted_series_count=0,
        impacted_rows_count=0,
        parsed_data_by_sheet_by_variant={"all_programs": {}},
    )

    text = output_path.read_text(encoding="utf-8")
    assert "missing_expected_segments=futures_cdx" in text
    assert 'segment "futures_cdx"' in text
    assert "Confirm segment 'futures_cdx' is captured for variant all_programs" in text
    assert "expected_segments_by_variant" in text


def test_write_needs_mapping_updates_unknown_canonical_key_for_unmapped_counterparty(
    tmp_path: Path,
) -> None:
    output_path = run_module._write_needs_mapping_updates(
        run_dir=tmp_path,
        fail_policy="strict",
        reconciliation_by_variant={
            "trend": {
                "missing_series": [
                    {
                        "sheet": "Total",
                        "error_type": "unmapped_counterparty",
                        "raw_counterparties": ["NewCo"],
                        "normalized_counterparties": [],
                    }
                ]
            }
        },
        total_gap_count=1,
        impacted_series_count=1,
        impacted_rows_count=2,
        parsed_data_by_sheet_by_variant={
            "trend": {
                "Total": {
                    "totals": [
                        {"counterparty": "NewCo", "Notional": 1.0},
                        {"counterparty": "NewCo", "Notional": 2.0},
                    ],
                    "futures": [],
                }
            }
        },
    )

    text = output_path.read_text(encoding="utf-8")
    assert 'raw_name="NewCo"' in text
    assert 'canonical_key="<unknown>"' in text
    assert "impacted_rows=2" in text
    # Without a known canonical key, the action should ask the maintainer to
    # define a brand-new canonical entry rather than extending an existing one.
    assert "Add a canonical entry for raw counterparty 'NewCo'" in text


def test_run_reconciliation_checks_warn_mode_writes_mapping_updates_for_combined_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    config.reconciliation = ReconciliationConfig(
        fail_policy="warn",
        expected_segments_by_variant={"all_programs": ["required_segment"]},
    )
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Counterparty A", "Notional": 1.0, "NotionalChange": 0.5},
                    {"counterparty": "Counterparty NEW", "Notional": 2.0, "NotionalChange": 0.1},
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Total": ("Counterparty A",)},
    )

    outcome = run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert outcome["reconciliation_results"]["status"] == "failed"
    mapping_updates = tmp_path / "NEEDS_MAPPING_UPDATES.txt"
    assert mapping_updates.exists()
    text = mapping_updates.read_text(encoding="utf-8")
    assert 'unmapped_counterparty raw_name="Counterparty NEW"' in text
    assert "missing_from_historical_headers=Counterparty NEW" in text
    assert "missing_expected_segments=required_segment" in text
    assert 'canonical_key="Counterparty NEW"' in text
    assert "config/name_registry.yml" in text
    assert "impacted_rows_count:" in text
    assert any("Reconciliation summary:" in warning for warning in warnings)


def test_run_reconciliation_checks_strict_mode_raises_before_outputs_for_missing_segment_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path, fail_policy="strict")
    config.reconciliation = ReconciliationConfig(
        fail_policy="strict",
        expected_segments_by_variant={"all_programs": ["required_segment"]},
    )
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Counterparty A", "Notional": 1.0, "NotionalChange": 0.5},
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Total": ("Counterparty A",)},
    )

    with pytest.raises(ValueError, match="Reconciliation strict mode failed"):
        run_module._run_reconciliation_checks(
            run_dir=tmp_path,
            config=config,
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
        )

    mapping_updates = tmp_path / "NEEDS_MAPPING_UPDATES.txt"
    assert mapping_updates.exists()
    text = mapping_updates.read_text(encoding="utf-8")
    assert "fail_policy: strict" in text
    assert "missing_expected_segments=required_segment" in text


def test_run_reconciliation_checks_attaches_per_finding_impacted_rows_to_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Counterparty A", "Notional": 1.0},
                    {"counterparty": "Counterparty A", "Notional": 2.0},
                    {"counterparty": "Counterparty B", "Notional": 3.0},
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty B",)},
    )

    outcome = run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    by_variant = outcome["reconciliation_results"]["by_variant"]
    missing_series = by_variant["all_programs"]["missing_series"]
    matching = [
        entry
        for entry in missing_series
        if "missing_from_historical_headers" in entry
        and "Counterparty A" in entry["missing_from_historical_headers"]
    ]
    assert matching, "missing_from_historical_headers entry for Counterparty A not found"
    entry = matching[0]
    # Per-finding impacted_rows and per-label breakdown are now persisted on the
    # manifest reconciliation_results so consumers can rank by blast radius.
    assert entry["impacted_rows"] == 2
    assert entry["impacted_rows_by_label"]["Counterparty A"] == 2


def test_manifest_impacted_rows_counts_only_matching_normalized_label() -> None:
    parsed_sections = {
        "totals": [
            {"counterparty": " ACME  LTD ", "normalized_label": "ACME LTD", "Notional": 1.0},
            {"counterparty": "ACME LTD", "normalized_label": "ACME LTD", "Notional": 2.0},
            {"counterparty": "Beta LLC", "normalized_label": "BETA LLC", "Notional": 3.0},
        ],
        "futures": [],
    }
    reconciliation_sheet_result = {
        "missing_from_historical_headers": [],
        "missing_from_data": [],
        "missing_normalized_counterparties": ["ACME LTD"],
    }

    impacted_series, impacted_rows = run_module._calculate_impacted_scope_for_sheet(
        parsed_sections=parsed_sections,
        reconciliation_sheet_result=reconciliation_sheet_result,
    )

    assert impacted_series == 1
    assert impacted_rows == 2


def test_run_reconciliation_checks_counts_only_impacted_series_when_other_rows_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Counterparty A", "Notional": 1.0},
                    {"counterparty": "Counterparty B", "Notional": 2.0},
                    {"counterparty": "Counterparty C", "Notional": 3.0},
                    {"counterparty": "Counterparty D", "Notional": 4.0},
                ]
            ),
            "futures": _FakeDataFrame(
                records=[
                    {
                        "account": "acct",
                        "description": "desc",
                        "class": "cls",
                        "fcm": "fcm",
                        "clearing_house": "CME",
                        "notional": 5.0,
                    }
                ]
            ),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A", "Counterparty D", "CME")},
    )

    run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    mapping_updates = tmp_path / "NEEDS_MAPPING_UPDATES.txt"
    assert mapping_updates.exists()
    text = mapping_updates.read_text(encoding="utf-8")
    assert "impacted_series_count: 2" in text
    assert "impacted_rows_count: 2" in text
    assert any("impacted_series=2" in warning for warning in warnings)
    assert any("impacted_rows=2" in warning for warning in warnings)


def test_run_reconciliation_checks_counts_missing_from_data_as_impacted_series_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Counterparty A", "Notional": 1.0},
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A", "Counterparty B", "Counterparty C")},
    )

    run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    mapping_updates = tmp_path / "NEEDS_MAPPING_UPDATES.txt"
    assert mapping_updates.exists()
    text = mapping_updates.read_text(encoding="utf-8")
    assert "impacted_series_count: 2" in text
    assert "impacted_rows_count: 0" in text
    assert any("impacted_series=2" in warning for warning in warnings)
    assert any("impacted_rows=0" in warning for warning in warnings)


def test_run_reconciliation_checks_segment_gaps_do_not_increase_impacted_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    config.reconciliation = ReconciliationConfig(
        fail_policy="warn",
        expected_segments_by_variant={"all_programs": ["swaps", "repo"]},
    )
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(records=[{"counterparty": "Counterparty A", "Notional": 1.0}]),
            "futures": _FakeDataFrame(
                records=[{"clearing_house": "CME", "segment": "swaps", "notional": 2.0}]
            ),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A", "CME")},
    )

    run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    mapping_updates = tmp_path / "NEEDS_MAPPING_UPDATES.txt"
    assert mapping_updates.exists()
    text = mapping_updates.read_text(encoding="utf-8")
    assert "impacted_series_count: 0" in text
    assert "impacted_rows_count: 0" in text
    assert any("impacted_series=0" in warning for warning in warnings)
    assert any("impacted_rows=0" in warning for warning in warnings)


def test_run_reconciliation_checks_segment_gaps_do_not_change_direct_impacted_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    config.reconciliation = ReconciliationConfig(
        fail_policy="warn",
        expected_segments_by_variant={"all_programs": ["swaps", "repo"]},
    )
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Counterparty A", "Notional": 1.0},
                    {"counterparty": "Counterparty B", "Notional": 2.0},
                ]
            ),
            "futures": _FakeDataFrame(
                records=[{"clearing_house": "CME", "segment": "swaps", "notional": 3.0}]
            ),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A", "CME")},
    )

    run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    mapping_updates = tmp_path / "NEEDS_MAPPING_UPDATES.txt"
    assert mapping_updates.exists()
    text = mapping_updates.read_text(encoding="utf-8")
    assert "impacted_series_count: 1" in text
    assert "impacted_rows_count: 1" in text
    assert any("impacted_series=1" in warning for warning in warnings)
    assert any("impacted_rows=1" in warning for warning in warnings)


def test_run_reconciliation_checks_strict_raises_unmapped_counterparty_error_from_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path, fail_policy="strict")
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(records=[{"counterparty": " ACME  LTD ", "Notional": 1.0}]),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }
    unmapped_error = UnmappedCounterpartyError(
        normalized_counterparty="ACME LTD",
        raw_counterparty=" ACME  LTD ",
        sheet="Total",
    )

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Total": ("Legacy Counterparty",)},
    )
    monkeypatch.setattr(
        run_module,
        "reconcile_series_coverage",
        lambda **_: {
            "gap_count": 1,
            "by_sheet": {},
            "warnings": [],
            "missing_series": [],
            "exceptions": [unmapped_error],
        },
    )

    with pytest.raises(UnmappedCounterpartyError) as exc_info:
        run_module._run_reconciliation_checks(
            run_dir=tmp_path,
            config=config,
            parsed_by_variant=parsed_by_variant,
            warnings=warnings,
        )

    assert exc_info.value is unmapped_error
    assert exc_info.value.raw_counterparty == " ACME  LTD "
    assert exc_info.value.normalized_counterparty == "ACME LTD"


def test_evaluate_cprs_ch_totals_reconciliation_passes_when_totals_match() -> None:
    result = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Counterparty A", "Notional": 60.0},
                    {"counterparty": "Counterparty B", "Notional": 40.0},
                ]
            ),
            "cprs_ch": _FakeDataFrame(
                records=[
                    {"Counterparty": "Counterparty A", "Notional": 70.0},
                    {"Counterparty": "Counterparty B", "Notional": 30.0},
                ]
            ),
        },
        variant="all_programs",
        mosers_workbook_path=None,
    )

    assert result["status"] == "passed"
    assert result["mosers_cprs_ch_total_notional"] == 100.0
    assert result["computed_total_notional"] == 100.0
    assert result["absolute_difference"] == 0.0
    assert "message" not in result


def test_cprs_ch_totals_reconciliation_rejects_non_finite_ch_notional() -> None:
    result = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": _FakeDataFrame(
                records=[{"counterparty": "Counterparty A", "Notional": 60.0}]
            ),
            "cprs_ch": _FakeDataFrame(
                records=[{"Counterparty": "Counterparty A", "Notional": float("nan")}]
            ),
        },
        variant="all_programs",
        mosers_workbook_path=None,
    )

    assert result["status"] == "failed"
    assert "CPRS-CH" in result["message"]
    assert "non-finite" in result["message"]
    assert "absolute_difference" not in result or math.isfinite(result["absolute_difference"])


def test_cprs_ch_totals_reconciliation_rejects_non_finite_fcm_notional() -> None:
    result = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": _FakeDataFrame(
                records=[{"counterparty": "Counterparty A", "Notional": float("inf")}]
            ),
            "cprs_ch": _FakeDataFrame(
                records=[{"Counterparty": "Counterparty A", "Notional": 60.0}]
            ),
        },
        variant="all_programs",
        mosers_workbook_path=None,
    )

    assert result["status"] == "failed"
    assert "CPRS-FCM" in result["message"]
    assert "non-finite" in result["message"]
    assert "absolute_difference" not in result or math.isfinite(result["absolute_difference"])


@pytest.mark.parametrize(
    ("ch_rows", "fcm_rows", "source"),
    [
        (
            [
                {"Counterparty": "Direct CH", "Notional": float("nan")},
                {"Counterparty": "Counterparty A", "Notional": 60.0},
            ],
            [{"counterparty": "Counterparty A", "Notional": 60.0}],
            "CPRS-CH",
        ),
        (
            [
                {"Counterparty": "Counterparty A", "Notional": 1e308},
                {"Counterparty": "Counterparty A", "Notional": 1e308},
            ],
            [{"counterparty": "Counterparty A", "Notional": 1e308}],
            "CPRS-CH",
        ),
        (
            [{"Counterparty": "Counterparty A", "Notional": -(10**400)}],
            [{"counterparty": "Counterparty A", "Notional": 1.0}],
            "CPRS-CH",
        ),
        (
            [{"Counterparty": "Counterparty A", "Notional": -1e308}],
            [{"counterparty": "Counterparty A", "Notional": 1e308}],
            "difference",
        ),
    ],
)
def test_cprs_ch_totals_reconciliation_rejects_overflow_and_unmatched_invalid_ch(
    ch_rows: list[dict[str, Any]], fcm_rows: list[dict[str, Any]], source: str
) -> None:
    result = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": _FakeDataFrame(records=fcm_rows),
            "cprs_ch": _FakeDataFrame(records=ch_rows),
        },
        variant="all_programs",
        mosers_workbook_path=None,
    )

    assert result["status"] == "failed"
    assert source in result["message"]
    assert "absolute_difference" not in result


def test_run_reconciliation_checks_records_cprs_ch_totals_mismatch_as_informational(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-name CH-vs-FCM mismatch is surfaced without becoming a gap.

    Production validation established that the CH-side figure is the reporting
    authority when the two source tabs differ. The synthetic values below retain
    that control-flow contract without retaining any production amount or entity
    pairing.
    """
    config = _minimal_workflow_config(tmp_path)
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[{"counterparty": "Counterparty A", "Notional": 75.0}]
            ),
            "futures": _FakeDataFrame(records=[]),
            "cprs_ch": _FakeDataFrame(
                records=[{"Counterparty": "Counterparty A", "Notional": 100.0}]
            ),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A",)},
    )

    outcome = run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert outcome["reconciliation_results"]["status"] == "passed"
    assert outcome["reconciliation_results"]["total_gap_count"] == 0
    all_programs_result = outcome["reconciliation_results"]["by_variant"]["all_programs"]
    assert all_programs_result["cprs_ch_totals_check"]["status"] == "informational"
    assert all_programs_result["cprs_ch_totals_check"]["absolute_difference"] == 25.0
    assert any("CPRS-CH total differs" in warning for warning in warnings)


def test_run_reconciliation_checks_strict_does_not_raise_for_totals_informational_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict mode must not raise on a CH-vs-FCM totals difference alone -- it is
    informational, not a gap (see the test above)."""
    config = _minimal_workflow_config(tmp_path, fail_policy="strict")
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[{"counterparty": "Counterparty A", "Notional": 10.0}]
            ),
            "futures": _FakeDataFrame(records=[]),
            "cprs_ch": _FakeDataFrame(
                records=[{"Counterparty": "Counterparty A", "Notional": 12.0}]
            ),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A",)},
    )

    outcome = run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert outcome["reconciliation_results"]["total_gap_count"] == 0
    all_programs_result = outcome["reconciliation_results"]["by_variant"]["all_programs"]
    assert all_programs_result["cprs_ch_totals_check"]["status"] == "informational"


def test_run_reconciliation_checks_strict_mode_fails_for_fail_data_quality_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuine series-coverage gap -- a series that HAD a position last month
    (Counterparty Z, populated in the prior workbook row) and is missing from this
    month's parsed data, i.e. a real month-over-month drop -- must still drive fail
    severity and a strict-mode raise. Uses matching totals/cprs_ch Notional amounts
    so this is isolated from the CH-vs-FCM totals check, which is informational-only
    (see the tests above) and must not be the thing masking or driving this
    behavior."""
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[{"counterparty": "Counterparty A", "Notional": 10.0}]
            ),
            "futures": _FakeDataFrame(records=[]),
            "cprs_ch": _FakeDataFrame(
                records=[{"Counterparty": "Counterparty A", "Notional": 10.0}]
            ),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Total": ("Counterparty A", "Counterparty Z")},
    )
    # Counterparty Z had a real position last month -> its absence now is a drop.
    monkeypatch.setattr(
        run_module,
        "_extract_prior_populated_series_by_sheet",
        lambda _: {"Total": ("Counterparty Z",)},
    )

    warn_config = _minimal_workflow_config(tmp_path, fail_policy="warn")
    warn_run_dir = tmp_path / "warn-mode"
    warn_run_dir.mkdir()
    warn_warnings: list[str] = []
    warn_outcome = run_module._run_reconciliation_checks(
        run_dir=warn_run_dir,
        config=warn_config,
        parsed_by_variant=parsed_by_variant,
        warnings=warn_warnings,
    )
    data_quality = build_data_quality(
        warn_warnings,
        unmatched_mappings=warn_outcome["unmatched_mappings"],
        reconciliation_results=warn_outcome["reconciliation_results"],
    )
    assert data_quality["overall_status"] == "fail"
    assert any(
        finding["code"] == "RECONCILIATION_GAPS" and finding["severity"] == "fail"
        for finding in data_quality["findings"]
    )

    strict_config = _minimal_workflow_config(tmp_path, fail_policy="strict")
    strict_run_dir = tmp_path / "strict-mode"
    strict_run_dir.mkdir()
    with pytest.raises(ValueError, match="Reconciliation strict mode failed"):
        run_module._run_reconciliation_checks(
            run_dir=strict_run_dir,
            config=strict_config,
            parsed_by_variant=parsed_by_variant,
            warnings=[],
        )


def test_run_reconciliation_checks_dormant_series_is_informational_not_a_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A historical-header series that had NO position last month and is still
    absent this month (dormant, not a drop) must be reported informationally and
    must not drive fail severity or a strict-mode raise."""
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[{"counterparty": "Counterparty A", "Notional": 10.0}]
            ),
            "futures": _FakeDataFrame(records=[]),
            "cprs_ch": _FakeDataFrame(
                records=[{"Counterparty": "Counterparty A", "Notional": 10.0}]
            ),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Total": ("Counterparty A", "Counterparty Z")},
    )
    # Counterparty Z was already dormant last month (not populated) -> not a drop.
    monkeypatch.setattr(
        run_module,
        "_extract_prior_populated_series_by_sheet",
        lambda _: {"Total": ("Counterparty A",)},
    )

    warn_config = _minimal_workflow_config(tmp_path, fail_policy="warn")
    warn_run_dir = tmp_path / "warn-mode"
    warn_run_dir.mkdir()
    warn_warnings: list[str] = []
    warn_outcome = run_module._run_reconciliation_checks(
        run_dir=warn_run_dir,
        config=warn_config,
        parsed_by_variant=parsed_by_variant,
        warnings=warn_warnings,
    )
    assert warn_outcome["reconciliation_results"]["total_gap_count"] == 0
    data_quality = build_data_quality(
        warn_warnings,
        unmatched_mappings=warn_outcome["unmatched_mappings"],
        reconciliation_results=warn_outcome["reconciliation_results"],
    )
    assert data_quality["overall_status"] != "fail"
    assert not any(finding["code"] == "RECONCILIATION_GAPS" for finding in data_quality["findings"])
    assert any(
        finding["code"] == "RECONCILIATION_DORMANT_SERIES" and finding["severity"] == "info"
        for finding in data_quality["findings"]
    )

    strict_config = _minimal_workflow_config(tmp_path, fail_policy="strict")
    strict_run_dir = tmp_path / "strict-mode"
    strict_run_dir.mkdir()
    # Dormant-only: strict mode must NOT raise.
    run_module._run_reconciliation_checks(
        run_dir=strict_run_dir,
        config=strict_config,
        parsed_by_variant=parsed_by_variant,
        warnings=[],
    )


def test_evaluate_cprs_ch_totals_reconciliation_uses_mosers_program_row_when_cprs_rows_absent() -> (
    None
):
    fixture_path = (
        Path("tests/fixtures") / "MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx"
    )
    result = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "synthetic",
                        "Notional": 49110.0,
                    }
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        },
        variant="all_programs",
        mosers_workbook_path=fixture_path,
    )

    assert result["status"] == "passed"
    assert result["expected_total_source"] == "cprs_ch_mosers_program_row"


def test_evaluate_cprs_ch_totals_reconciliation_excludes_ch_only_clearing_houses() -> None:
    """Regression test for a real incident: the CH tab's rollup is a superset of
    the FCM tab's -- it also includes clearing houses reached directly (not via
    an FCM), which the FCM tab structurally never lists. Comparing unfiltered
    totals produced a real false-positive mismatch, whose size traced entirely to
    those clearing-house-direct rows that the FCM tab has no row for at all.
    Restricting the CH-side sum to counterparties the FCM totals actually
    cover must make same-value counterparties net out to a clean pass."""
    result = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": _FakeDataFrame(
                records=[
                    {"counterparty": "Barclays", "Notional": 60.0},
                    {"counterparty": "Citibank", "Notional": 40.0},
                ]
            ),
            "cprs_ch": _FakeDataFrame(
                records=[
                    {"Counterparty": "Barclays", "Notional": 60.0},
                    {"Counterparty": "Citibank", "Notional": 40.0},
                    {"Counterparty": "CME Clearing House", "Notional": 500.0},
                ]
            ),
        },
        variant="all_programs",
        mosers_workbook_path=None,
    )

    assert result["status"] == "passed"
    assert result["mosers_cprs_ch_total_notional"] == 100.0
    assert result["computed_total_notional"] == 100.0


def test_evaluate_cprs_ch_totals_reconciliation_skips_when_fcm_totals_section_absent() -> None:
    """Regression test for a real incident: the Trend variant's CPRS-FCM sheet has
    no "Total by Counterparty/FCM" section by design (cprs_fcm.py documents this:
    "Trend: futures detail present, totals absent/minimal"). Treating that
    structurally-empty totals table as a real zero produced a guaranteed
    false-positive FAIL every month, comparing a real non-zero CH total against
    an FCM total that was never present to begin with."""
    result = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": _FakeDataFrame(records=[]),
            "cprs_ch": _FakeDataFrame(
                records=[{"Counterparty": "Counterparty A", "Notional": 150.0}]
            ),
        },
        variant="trend",
        mosers_workbook_path=None,
    )

    assert result["status"] == "skipped"
    assert "absent" in result["message"]
    assert "computed_total_notional" not in result


def test_evaluate_class_breakdown_sanity_passes_for_consistent_rows() -> None:
    result = run_module._evaluate_class_breakdown_sanity(
        parsed_sections={
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "Counterparty A",
                        "TIPS": 10.0,
                        "Treasury": 20.0,
                        "Equity": 30.0,
                        "Commodity": 5.0,
                        "Currency": -5.0,
                        "Notional": 60.0,
                    }
                ]
            )
        },
        variant="all_programs",
    )

    assert result["status"] == "passed"
    assert result["checked_row_count"] == 1
    assert result["inconsistent_row_count"] == 0
    assert result["out_of_bounds_row_count"] == 0


def test_evaluate_class_breakdown_sanity_fails_for_inconsistent_and_out_of_bounds_rows() -> None:
    result = run_module._evaluate_class_breakdown_sanity(
        parsed_sections={
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "Counterparty A",
                        "TIPS": 70.0,
                        "Treasury": 10.0,
                        "Equity": 0.0,
                        "Commodity": 0.0,
                        "Currency": 0.0,
                        "Notional": 50.0,
                    }
                ]
            )
        },
        variant="all_programs",
    )

    assert result["status"] == "failed"
    assert result["inconsistent_row_count"] == 1
    assert result["out_of_bounds_row_count"] == 1
    assert "Class breakdown sanity check failed" in result["message"]


def test_run_reconciliation_checks_records_class_breakdown_sanity_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _minimal_workflow_config(tmp_path)
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "Counterparty A",
                        "TIPS": 1.0,
                        "Treasury": 1.0,
                        "Equity": 1.0,
                        "Commodity": 1.0,
                        "Currency": 1.0,
                        "Notional": 3.0,
                    }
                ]
            ),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
        "trend": {"totals": _FakeDataFrame(records=[]), "futures": _FakeDataFrame(records=[])},
    }

    monkeypatch.setattr(
        run_module,
        "_extract_historical_series_headers_by_sheet",
        lambda _: {"Sheet A": ("Counterparty A",)},
    )

    outcome = run_module._run_reconciliation_checks(
        run_dir=tmp_path,
        config=config,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert outcome["reconciliation_results"]["status"] == "failed"
    assert outcome["reconciliation_results"]["total_gap_count"] == 2
    all_programs_result = outcome["reconciliation_results"]["by_variant"]["all_programs"]
    assert all_programs_result["class_breakdown_sanity_check"]["status"] == "failed"
    assert any("Class breakdown sanity check failed" in warning for warning in warnings)


def test_run_pipeline_writes_expected_outputs_and_manifest(
    tmp_path: Path, fake_pandas: None
) -> None:
    fixtures = Path("tests/fixtures")
    output_root = tmp_path / "runs"

    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {output_root}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    run_dir = run_pipeline(config_path)

    assert run_dir == tmp_path / "runs" / "2025-12-31"
    assert run_dir.exists()

    manifest_path = run_dir / "manifest.json"
    assert manifest_path.exists()

    expected_outputs = [
        run_dir / "Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx",
        run_dir / "Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx",
        run_dir / "Historical Counterparty Risk Graphs - LLC 3 Year.xlsx",
        run_dir / "all_programs-mosers-input.xlsx",
        run_dir / "ex_trend-mosers-input.xlsx",
        run_dir / "trend-mosers-input.xlsx",
        run_dir / "Monthly Counterparty Exposure Report (Master) - 2025-12-31.pptx",
        run_dir / "Monthly Counterparty Exposure Report - 2025-12-31.pptx",
    ]
    for output_file in expected_outputs:
        assert output_file.exists(), f"Missing output file: {output_file}"

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["as_of_date"] == "2025-12-31"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", manifest["run_date"])
    assert manifest["config_snapshot"]["output_root"] == str(output_root)
    assert "DATA_QUALITY_SUMMARY.txt" in manifest["output_paths"]
    summary_path = run_dir / "DATA_QUALITY_SUMMARY.txt"
    assert summary_path.exists()
    summary_text = summary_path.read_text(encoding="utf-8")
    assert "Counterparty Risk Data Quality Summary" in summary_text
    assert "Recommended actions:" in summary_text

    for output_path in manifest["output_paths"]:
        assert not Path(output_path).is_absolute()
        assert (run_dir / output_path).exists(), f"Manifest references missing path: {output_path}"

    assert "PPT links not refreshed; COM refresh skipped" in manifest["warnings"]
    assert (
        "Input validation: optional inputs unavailable (raw_nisa_all_programs_xlsx)."
        in manifest["warnings"]
    )
    assert manifest["unmatched_mappings"]["count"] >= 0
    assert isinstance(manifest["unmatched_mappings"]["by_variant"], dict)
    assert manifest["missing_inputs"]["is_complete"] is True
    assert manifest["missing_inputs"]["missing_required"] == []
    assert manifest["reconciliation_results"]["status"] in {"passed", "failed"}
    assert manifest["reconciliation_results"]["fail_policy"] in {"warn", "strict"}
    by_variant = manifest["reconciliation_results"]["by_variant"]
    assert isinstance(by_variant, dict)
    assert by_variant
    for variant_result in by_variant.values():
        by_sheet = variant_result["by_sheet"]
        assert isinstance(by_sheet, dict)
        assert by_sheet
        for sheet_result in by_sheet.values():
            canonical_key_by_series = sheet_result["canonical_key_by_series"]
            assert isinstance(canonical_key_by_series, dict)
            counterparties_in_data = sheet_result["counterparties_in_data"]
            clearing_houses_in_data = sheet_result["clearing_houses_in_data"]
            for series_label in set(counterparties_in_data).union(clearing_houses_in_data):
                assert series_label in canonical_key_by_series
                canonical_value = canonical_key_by_series[series_label]
                assert isinstance(canonical_value, str)
                assert canonical_value.strip()

    expected_hashes = {
        "mosers_all_programs_xlsx": _sha256(
            fixtures / "MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx"
        ),
        "mosers_ex_trend_xlsx": _sha256(
            fixtures / "MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx"
        ),
        "mosers_trend_xlsx": _sha256(
            fixtures / "MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx"
        ),
        "hist_all_programs_3yr_xlsx": _sha256(
            fixtures / "Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx"
        ),
        "hist_ex_llc_3yr_xlsx": _sha256(
            fixtures / "Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx"
        ),
        "hist_llc_3yr_xlsx": _sha256(
            fixtures / "Historical Counterparty Risk Graphs - LLC 3 Year.xlsx"
        ),
        "monthly_pptx": _sha256(fixtures / "Monthly Counterparty Exposure Report.pptx"),
    }
    assert manifest["input_hashes"] == expected_hashes

    for variant in ("all_programs", "ex_trend", "trend"):
        assert variant in manifest["top_exposures"]
        assert variant in manifest["top_changes_per_variant"]

    all_programs_exposures = manifest["top_exposures"]["all_programs"]
    assert all_programs_exposures
    exposure_evidence = all_programs_exposures[0]["evidence"]
    assert exposure_evidence["source_id"] in manifest["input_hashes"]
    assert exposure_evidence["source_id"] == "mosers_all_programs_xlsx"
    assert exposure_evidence["sheet"]
    assert exposure_evidence["row"] is not None
    assert exposure_evidence["method"] == "nisa_parser"

    langsmith_records = [
        json.loads(line)
        for line in (run_dir / "langsmith-fleet.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all("source_id" not in record for record in langsmith_records)
    assert all("evidence" not in record for record in langsmith_records)


def test_optional_input_provenance_hashes(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manifest hashes track active external sources, not generated images or idle options.

    Issue #1189: reuse `_write_scope_workflow_config`'s tiny real XLSX/PPTX helpers so
    Gate never reloads style-heavy archive workbooks for this hashing contract.
    """

    openpyxl = pytest.importorskip("openpyxl")
    fixtures = Path("tests/fixtures").resolve()
    tmp_root = tmp_path.resolve()
    # The hashing contract needs real readable inputs, not the archive's large
    # style tables. Keep production header/date reads and manifest construction,
    # using the same small XLSX/PPTX inputs as the other focused pipeline gates.
    input_config = run_module.load_config(_write_scope_workflow_config(tmp_path))
    required_fields = (
        "mosers_all_programs_xlsx",
        "mosers_ex_trend_xlsx",
        "mosers_trend_xlsx",
        "hist_all_programs_3yr_xlsx",
        "hist_ex_llc_3yr_xlsx",
        "hist_llc_3yr_xlsx",
        "monthly_pptx",
    )
    required_hashes = {}
    for field in required_fields:
        path = Path(getattr(input_config, field)).resolve()
        assert path.is_relative_to(tmp_root), path
        assert path.exists()
        required_hashes[field] = _sha256(path)
    screenshot = tmp_path / "external.png"
    shutil.copyfile(fixtures / "screenshots/slide_1.png", screenshot)
    # Optional maturity source uses the same tiny real workbook helper pattern.
    maturity_workbook = tmp_path / "exposure-maturity.xlsx"
    maturity_book = openpyxl.Workbook()
    maturity_book.save(maturity_workbook)
    maturity_book.close()
    generated_source = fixtures / "screenshots/slide_2.png"

    def generated_screenshot(
        *, workbook_paths: Any, config: WorkflowConfig, run_dir: Path, warnings: list[str]
    ) -> dict[str, Path]:
        generated = run_dir / "_screenshots" / "internal.png"
        generated.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(generated_source, generated)
        # Exercise the production merge rule as well as generated-only input:
        # the explicit slide1 source must win this collision.
        return {"slide1": generated, "slide2": generated}

    monkeypatch.setattr(run_module, "_generate_cprs_screenshot_inputs", generated_screenshot)
    # Keep the production config loading, optional-input validation, generated-image
    # merge, hashing, and manifest write boundary. Stub unrelated report calculations
    # and writers so repeated byte-mutation runs stay focused and fast.
    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: _minimal_parsed_by_variant())
    monkeypatch.setattr(run_module, "_validate_parsed_inputs", lambda _: None)
    monkeypatch.setattr(run_module, "_run_reconciliation_checks", lambda **kwargs: {})
    monkeypatch.setattr(run_module, "_compute_metrics", lambda _: ({}, {}))
    monkeypatch.setattr(run_module, "_write_risk_outputs", lambda **kwargs: [])
    monkeypatch.setattr(run_module, "_compute_and_write_concentration_metrics", lambda **kwargs: [])
    monkeypatch.setattr(run_module, "_write_change_attribution_outputs", lambda **kwargs: [])
    monkeypatch.setattr(
        run_module,
        "_compute_and_write_limit_breaches",
        lambda **kwargs: run_module.LimitBreachEvaluation(csv_path=None, breach_count=0),
    )
    monkeypatch.setattr(run_module, "_update_historical_outputs", lambda **kwargs: [])

    validated_screenshot_inputs: dict[str, dict[str, Path]] = {}

    def validate_screenshot_inputs_at_report_boundary(
        *, run_dir: Path, config: WorkflowConfig, **_: Any
    ) -> tuple[list[Path], run_module.PptProcessingResult]:
        if run_module._ppt_screenshot_output_active(config):
            validated_screenshot_inputs[run_dir.name] = (
                run_module._resolve_screenshot_input_mapping(config)
            )
        return [], run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS)

    monkeypatch.setattr(
        run_module,
        "_call_write_outputs",
        validate_screenshot_inputs_at_report_boundary,
    )

    def manifest_for(*, wal_active: bool, screenshot_active: bool, run_name: str) -> dict[str, Any]:
        config_path = tmp_path / f"{run_name}.yml"
        config_lines = [
            "as_of_date: 2025-12-31",
            f"mosers_all_programs_xlsx: {input_config.mosers_all_programs_xlsx}",
            f"mosers_ex_trend_xlsx: {input_config.mosers_ex_trend_xlsx}",
            f"mosers_trend_xlsx: {input_config.mosers_trend_xlsx}",
            f"hist_all_programs_3yr_xlsx: {input_config.hist_all_programs_3yr_xlsx}",
            f"hist_ex_llc_3yr_xlsx: {input_config.hist_ex_llc_3yr_xlsx}",
            f"hist_llc_3yr_xlsx: {input_config.hist_llc_3yr_xlsx}",
            f"monthly_pptx: {input_config.monthly_pptx}",
            f"exposure_summary_xlsx: {maturity_workbook}",
            "enable_screenshot_replacement: true",
            "screenshot_inputs:",
            f"  slide1: {screenshot}",
            f"output_root: {tmp_path / run_name}",
            "output_generators:",
            "  - name: historical_workbook",
            "    registration: builtin:historical_workbook",
            "    stage: historical",
            "  - name: historical_wal_workbook",
            "    registration: builtin:historical_wal_workbook",
            "    stage: historical",
            f"    enabled: {str(wal_active).lower()}",
            "  - name: ppt_screenshot",
            "    registration: builtin:ppt_screenshot",
            "    stage: ppt_master",
            f"    enabled: {str(screenshot_active).lower()}",
            "  - name: ppt_link_refresh",
            "    registration: builtin:ppt_link_refresh",
            "    stage: ppt_refresh",
            "  - name: pdf_export",
            "    registration: builtin:pdf_export",
            "    stage: ppt_post_distribution",
        ]
        config_path.write_text("\n".join(config_lines) + "\n", encoding="utf-8")
        run_dir = run_pipeline(config_path, output_dir=tmp_path / run_name)
        hashes = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["input_hashes"]
        # Each optional-input scenario must retain all seven real source hashes
        # and include only the optional sources consumed by its active outputs.
        expected_hashes = dict(required_hashes)
        if wal_active:
            expected_hashes["exposure_summary_xlsx"] = _sha256(maturity_workbook)
        if screenshot_active:
            expected_hashes["screenshot_inputs.slide1"] = _sha256(screenshot)
        assert hashes == expected_hashes
        return hashes

    original = manifest_for(wal_active=True, screenshot_active=True, run_name="original")
    assert original["exposure_summary_xlsx"] == _sha256(maturity_workbook)
    assert original["screenshot_inputs.slide1"] == _sha256(screenshot)
    assert "screenshot_inputs.slide2" not in original
    assert validated_screenshot_inputs["original"]["slide1"] == screenshot.resolve()
    generated_input = validated_screenshot_inputs["original"]["slide2"]
    assert generated_input == (tmp_path / "original/_screenshots/internal.png").resolve()
    assert generated_input.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert _sha256(generated_input) not in original.values()
    assert {key for key in original if key.startswith("screenshot_inputs.")} == {
        "screenshot_inputs.slide1"
    }

    # A regenerated intermediate must not alter provenance or override the
    # colliding external slide1 source, even when its image bytes change.
    generated_source = fixtures / "screenshots/slide_1.png"
    generated_changed = manifest_for(
        wal_active=True, screenshot_active=True, run_name="generated-changed"
    )
    regenerated_input = validated_screenshot_inputs["generated-changed"]["slide2"]
    assert _sha256(regenerated_input) != _sha256(generated_input)
    assert validated_screenshot_inputs["generated-changed"]["slide1"] == screenshot.resolve()
    assert generated_changed == original

    wal_disabled = manifest_for(wal_active=False, screenshot_active=True, run_name="wal-disabled")
    assert "exposure_summary_xlsx" not in wal_disabled
    assert wal_disabled["screenshot_inputs.slide1"] == _sha256(screenshot)

    screenshot_disabled = manifest_for(
        wal_active=True, screenshot_active=False, run_name="screenshot-disabled"
    )
    assert screenshot_disabled["exposure_summary_xlsx"] == _sha256(maturity_workbook)
    assert not any(key.startswith("screenshot_inputs.") for key in screenshot_disabled)

    workbook = openpyxl.load_workbook(maturity_workbook)
    workbook.active.cell(row=100, column=20, value="provenance-change")
    workbook.save(maturity_workbook)
    workbook.close()
    workbook_changed = manifest_for(
        wal_active=True, screenshot_active=True, run_name="workbook-changed"
    )
    assert (
        workbook_changed["exposure_summary_xlsx"]
        == _sha256(maturity_workbook)
        != original["exposure_summary_xlsx"]
    )
    assert workbook_changed["screenshot_inputs.slide1"] == original["screenshot_inputs.slide1"]

    # Mutate each optional source separately so a manifest regression cannot
    # accidentally couple screenshot hashes to workbook bytes (or vice versa).
    shutil.copyfile(fixtures / "screenshots/slide_2.png", screenshot)
    changed = manifest_for(wal_active=True, screenshot_active=True, run_name="changed")
    assert (
        changed["exposure_summary_xlsx"]
        == _sha256(maturity_workbook)
        != original["exposure_summary_xlsx"]
    )
    assert (
        changed["screenshot_inputs.slide1"]
        == _sha256(screenshot)
        != original["screenshot_inputs.slide1"]
    )
    assert changed["exposure_summary_xlsx"] == workbook_changed["exposure_summary_xlsx"]

    disabled = manifest_for(wal_active=False, screenshot_active=False, run_name="disabled")
    assert "exposure_summary_xlsx" not in disabled
    assert not any(key.startswith("screenshot_inputs.") for key in disabled)


def test_optional_input_provenance_hashes_implicit_cash_override(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #1252: an auto-discovered cash_overrides_<as_of_date>.csv is hashed in the manifest."""

    input_config = run_module.load_config(_write_scope_workflow_config(tmp_path))
    cash_source = tmp_path / "repo-cash.csv"
    cash_source.write_text("counterparty,cash_value\nCIBC,2.0\n", encoding="utf-8")
    override_name = "cash_overrides_2025-12-31.csv"

    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: _minimal_parsed_by_variant())
    monkeypatch.setattr(run_module, "_validate_parsed_inputs", lambda _: None)
    monkeypatch.setattr(run_module, "_run_reconciliation_checks", lambda **kwargs: {})
    monkeypatch.setattr(run_module, "_compute_metrics", lambda _: ({}, {}))
    monkeypatch.setattr(run_module, "_write_risk_outputs", lambda **kwargs: [])
    monkeypatch.setattr(run_module, "_compute_and_write_concentration_metrics", lambda **kwargs: [])
    monkeypatch.setattr(run_module, "_write_change_attribution_outputs", lambda **kwargs: [])
    monkeypatch.setattr(
        run_module,
        "_compute_and_write_limit_breaches",
        lambda **kwargs: run_module.LimitBreachEvaluation(csv_path=None, breach_count=0),
    )
    monkeypatch.setattr(run_module, "_update_historical_outputs", lambda **kwargs: [])
    monkeypatch.setattr(
        run_module,
        "_call_write_outputs",
        lambda **kwargs: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        ),
    )

    def write_override(path: Path, cash_value: float) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"counterparty,cash_value,note\nCIBC,{cash_value},manual\n", encoding="utf-8"
        )
        return path

    def manifest_hashes(
        run_name: str, *, config_name: str | None = None, explicit_override: Path | None = None
    ) -> tuple[dict[str, str], Path]:
        config_dir = tmp_path / f"{config_name or run_name}-config"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_path = config_dir / "workflow.yml"
        config_lines = [
            "as_of_date: 2025-12-31",
            f"mosers_all_programs_xlsx: {input_config.mosers_all_programs_xlsx}",
            f"mosers_ex_trend_xlsx: {input_config.mosers_ex_trend_xlsx}",
            f"mosers_trend_xlsx: {input_config.mosers_trend_xlsx}",
            f"hist_all_programs_3yr_xlsx: {input_config.hist_all_programs_3yr_xlsx}",
            f"hist_ex_llc_3yr_xlsx: {input_config.hist_ex_llc_3yr_xlsx}",
            f"hist_llc_3yr_xlsx: {input_config.hist_llc_3yr_xlsx}",
            f"monthly_pptx: {input_config.monthly_pptx}",
            "cash_source_type: csv",
            f"cash_source_path: {cash_source}",
            f"output_root: {tmp_path / run_name}",
        ]
        if explicit_override is not None:
            config_lines.append(f"cash_overrides_csv: {explicit_override}")
        config_path.write_text("\n".join(config_lines) + "\n", encoding="utf-8")
        run_dir = run_pipeline(config_path, output_dir=tmp_path / run_name)
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        return manifest["input_hashes"], config_dir

    unrelated_cwd = tmp_path / "unrelated-cwd"
    unrelated_cwd.mkdir()
    monkeypatch.chdir(unrelated_cwd)

    # Config-directory discovery: the consumed override's bytes land in the manifest.
    config_dir_override = write_override(tmp_path / "config-dir-config" / override_name, 8.0)
    hashes, _ = manifest_hashes("config-dir")
    assert hashes["cash_source_path"] == _sha256(cash_source)
    original_hash = hashes["cash_overrides_csv"]
    assert original_hash == _sha256(config_dir_override)

    # Changing the override bytes changes the recorded provenance.
    write_override(config_dir_override, 9.0)
    changed, _ = manifest_hashes("config-dir-changed", config_name="config-dir")
    assert changed["cash_overrides_csv"] == _sha256(config_dir_override) != original_hash

    # CWD fallback when the config directory has no override file.
    cwd_override = write_override(unrelated_cwd / override_name, 6.0)
    hashes, config_dir = manifest_hashes("cwd-fallback")
    assert not (config_dir / override_name).exists()
    assert hashes["cash_overrides_csv"] == _sha256(cwd_override)

    # An explicit config.cash_overrides_csv wins over config-dir and CWD files.
    explicit = write_override(tmp_path / "explicit-overrides.csv", 5.0)
    write_override(tmp_path / "explicit-config" / override_name, 4.0)
    hashes, _ = manifest_hashes("explicit", explicit_override=explicit)
    assert hashes["cash_overrides_csv"] == _sha256(explicit)
    assert len({_sha256(explicit), _sha256(cwd_override), original_hash}) == 3

    # No override consumed: the key is omitted.
    cwd_override.unlink()
    hashes, _ = manifest_hashes("none-consumed")
    assert "cash_overrides_csv" not in hashes
    assert hashes["cash_source_path"] == _sha256(cash_source)


def test_write_risk_outputs_writes_rankings_and_top_movers(tmp_path: Path) -> None:
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "A",
                        "Notional": 100.0,
                        "AnnualizedVolatility": 0.3,
                        "NotionalChange": 10.0,
                        "PositionUSD": 200.0,
                        "Vol": 0.2,
                        "PositionUSDChange": 20.0,
                    },
                    {
                        "counterparty": "B",
                        "Notional": 50.0,
                        "AnnualizedVolatility": 0.1,
                        "NotionalChange": 5.0,
                        "PositionUSD": 300.0,
                        "Vol": 0.1,
                        "PositionUSDChange": -10.0,
                    },
                ]
            )
        }
    }

    output_paths = run_module._write_risk_outputs(
        run_dir=tmp_path, parsed_by_variant=parsed_by_variant, warnings=warnings
    )

    assert tmp_path / "risk_rankings.csv" in output_paths
    assert tmp_path / "risk_top_movers.csv" in output_paths

    with (tmp_path / "risk_rankings.csv").open("r", encoding="utf-8", newline="") as stream:
        ranking_rows = list(csv.DictReader(stream))
    assert any(
        row["proxy_name"] == "risk_proxy_notional_annualized_volatility" and row["rank"] == "1"
        for row in ranking_rows
    )
    assert any(
        row["proxy_name"] == "risk_proxy_notional_annualized_volatility"
        and row["formula"] == "Notional * AnnualizedVolatility"
        for row in ranking_rows
    )
    assert any(
        row["proxy_name"] == "risk_proxy_position_usd_vol" and row["rank"] == "1"
        for row in ranking_rows
    )
    assert any(
        row["proxy_name"] == "risk_proxy_position_usd_vol" and row["formula"] == "PositionUSD * Vol"
        for row in ranking_rows
    )

    with (tmp_path / "risk_top_movers.csv").open("r", encoding="utf-8", newline="") as stream:
        mover_rows = list(csv.DictReader(stream))
    assert {row["proxy_name"] for row in mover_rows} == {
        "risk_proxy_notional_annualized_volatility",
        "risk_proxy_position_usd_vol",
    }
    assert {row["formula"] for row in mover_rows} == {
        "Notional * AnnualizedVolatility",
        "PositionUSD * Vol",
    }
    assert "risk_rankings.csv skipped" not in "\n".join(warnings)


def test_build_risk_proxy_summary_reports_computed_and_skipped_outputs(tmp_path: Path) -> None:
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "A",
                        "Notional": 100.0,
                        "AnnualizedVolatility": 0.3,
                        "NotionalChange": 10.0,
                    }
                ]
            )
        },
        "trend": {"totals": _FakeDataFrame(records=[{"counterparty": "B", "Notional": 50.0}])},
    }

    summary = run_module._build_risk_proxy_summary(
        parsed_by_variant=parsed_by_variant,
        output_paths=[tmp_path / "risk_rankings.csv", tmp_path / "risk_top_movers.csv"],
    )

    assert summary["outputs"] == {
        "risk_rankings": "risk_rankings.csv",
        "risk_top_movers": "risk_top_movers.csv",
    }
    notional_entry = summary["by_variant"]["all_programs"][
        "risk_proxy_notional_annualized_volatility"
    ]
    assert notional_entry["status"] == "computed"
    assert notional_entry["formula"] == "Notional * AnnualizedVolatility"
    assert notional_entry["delta_source_column"] == "NotionalChange"
    position_entry = summary["by_variant"]["trend"]["risk_proxy_position_usd_vol"]
    assert position_entry["status"] == "skipped"
    assert position_entry["missing_columns"] == ["PositionUSD", "Vol"]
    assert position_entry["top_movers_skipped_reason"] == "proxy inputs unavailable"


def test_write_risk_outputs_warns_and_skips_rankings_when_proxy_columns_missing(
    tmp_path: Path,
) -> None:
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(records=[{"counterparty": "A", "Notional": 100.0}])
        }
    }

    output_paths = run_module._write_risk_outputs(
        run_dir=tmp_path, parsed_by_variant=parsed_by_variant, warnings=warnings
    )

    assert output_paths == []
    assert not (tmp_path / "risk_rankings.csv").exists()
    assert any("missing required columns (AnnualizedVolatility)" in warning for warning in warnings)
    assert any("missing required columns (PositionUSD, Vol)" in warning for warning in warnings)
    assert any("risk_rankings.csv skipped" in warning for warning in warnings)


def test_write_risk_outputs_creates_partial_outputs_when_only_notional_proxy_exists(
    tmp_path: Path,
) -> None:
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "A",
                        "Notional": 120.0,
                        "AnnualizedVolatility": 0.25,
                        "NotionalChange": 12.0,
                    }
                ]
            )
        }
    }

    output_paths = run_module._write_risk_outputs(
        run_dir=tmp_path, parsed_by_variant=parsed_by_variant, warnings=warnings
    )

    assert tmp_path / "risk_rankings.csv" in output_paths
    assert tmp_path / "risk_top_movers.csv" in output_paths
    with (tmp_path / "risk_rankings.csv").open("r", encoding="utf-8", newline="") as stream:
        ranking_rows = list(csv.DictReader(stream))
    assert {row["proxy_name"] for row in ranking_rows} == {
        "risk_proxy_notional_annualized_volatility"
    }
    assert any("missing required columns (PositionUSD, Vol)" in warning for warning in warnings)


def test_rank_proxy_rows_breaks_ties_by_canonical_counterparty_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Resolution:
        def __init__(self, canonical_key: str) -> None:
            self.canonical_key = canonical_key
            self.canonical_name = canonical_key

    canonical_keys = {
        "Z Display": "a-canonical",
        "A Display": "z-canonical",
    }

    monkeypatch.setattr(
        run_module,
        "normalize_counterparty_with_source",
        lambda counterparty: _Resolution(canonical_keys[str(counterparty)]),
    )

    rows = run_module._rank_proxy_rows(
        variant="all_programs",
        proxy_column="risk_proxy_notional_annualized_volatility",
        records=[
            {"counterparty": "A Display", "risk_proxy_notional_annualized_volatility": 10.0},
            {"counterparty": "Z Display", "risk_proxy_notional_annualized_volatility": 10.0},
        ],
    )

    assert [row["counterparty"] for row in rows] == ["Z Display", "A Display"]


def test_notional_top_movers_break_ties_by_canonical_counterparty_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Resolution:
        def __init__(self, canonical_key: str) -> None:
            self.canonical_key = canonical_key
            self.canonical_name = canonical_key

    canonical_keys = {
        "Z Display": "a-canonical",
        "A Display": "z-canonical",
    }

    monkeypatch.setattr(
        run_module,
        "normalize_counterparty_with_source",
        lambda counterparty: _Resolution(canonical_keys[str(counterparty)]),
    )

    rows = run_module._mover_rows_for_notional_proxy(
        variant="all_programs",
        change_field="NotionalChange",
        records=[
            {
                "counterparty": "A Display",
                "Notional": 100.0,
                "AnnualizedVolatility": 0.5,
                "NotionalChange": 20.0,
            },
            {
                "counterparty": "Z Display",
                "Notional": 100.0,
                "AnnualizedVolatility": 0.5,
                "NotionalChange": 20.0,
            },
        ],
    )

    assert [row["counterparty"] for row in rows] == ["Z Display", "A Display"]
    assert [row["rank"] for row in rows] == [1, 2]


def test_position_top_movers_break_ties_by_canonical_counterparty_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Resolution:
        def __init__(self, canonical_key: str) -> None:
            self.canonical_key = canonical_key
            self.canonical_name = canonical_key

    canonical_keys = {
        "Z Display": "a-canonical",
        "A Display": "z-canonical",
    }

    monkeypatch.setattr(
        run_module,
        "normalize_counterparty_with_source",
        lambda counterparty: _Resolution(canonical_keys[str(counterparty)]),
    )

    rows = run_module._mover_rows_for_position_proxy(
        variant="all_programs",
        change_field="PositionUSDChange",
        records=[
            {
                "counterparty": "A Display",
                "PositionUSD": 100.0,
                "Vol": 0.25,
                "PositionUSDChange": -20.0,
            },
            {
                "counterparty": "Z Display",
                "PositionUSD": 100.0,
                "Vol": 0.25,
                "PositionUSDChange": 20.0,
            },
        ],
    )

    assert [row["counterparty"] for row in rows] == ["Z Display", "A Display"]
    assert [row["rank"] for row in rows] == [1, 2]


def test_write_risk_outputs_writes_rankings_in_deterministic_variant_order(tmp_path: Path) -> None:
    warnings: list[str] = []
    parsed_by_variant = {
        "trend": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "Trend Cpty",
                        "Notional": 75.0,
                        "AnnualizedVolatility": 0.2,
                    }
                ]
            )
        },
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "All Cpty",
                        "Notional": 100.0,
                        "AnnualizedVolatility": 0.3,
                    }
                ]
            )
        },
    }

    output_paths = run_module._write_risk_outputs(
        run_dir=tmp_path, parsed_by_variant=parsed_by_variant, warnings=warnings
    )

    assert tmp_path / "risk_rankings.csv" in output_paths
    with (tmp_path / "risk_rankings.csv").open("r", encoding="utf-8", newline="") as stream:
        ranking_rows = list(csv.DictReader(stream))

    assert [row["variant"] for row in ranking_rows] == ["all_programs", "trend"]
    assert any("missing required columns (PositionUSD, Vol)" in warning for warning in warnings)


def test_write_risk_outputs_warns_when_prior_period_columns_missing(tmp_path: Path) -> None:
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "A",
                        "Notional": 120.0,
                        "AnnualizedVolatility": 0.25,
                        "PositionUSD": 400.0,
                        "Vol": 0.4,
                    }
                ]
            )
        }
    }

    output_paths = run_module._write_risk_outputs(
        run_dir=tmp_path, parsed_by_variant=parsed_by_variant, warnings=warnings
    )

    assert tmp_path / "risk_rankings.csv" in output_paths
    assert tmp_path / "risk_top_movers.csv" not in output_paths
    assert any(
        "missing prior-period notional delta column (one of: NotionalChange, NotionalChangeFromPriorMonth)"
        in warning
        for warning in warnings
    )
    assert any(
        "missing prior-period position delta column (one of: PositionUSDChange, PositionChangeFromPriorMonth)"
        in warning
        for warning in warnings
    )


def test_write_risk_outputs_skips_movers_when_prior_period_values_invalid(tmp_path: Path) -> None:
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "A",
                        "Notional": 120.0,
                        "AnnualizedVolatility": 0.25,
                        "NotionalChange": "not-a-number",
                        "PositionUSD": 400.0,
                        "Vol": 0.4,
                        "PositionUSDChange": None,
                    }
                ]
            )
        }
    }

    output_paths = run_module._write_risk_outputs(
        run_dir=tmp_path, parsed_by_variant=parsed_by_variant, warnings=warnings
    )

    assert tmp_path / "risk_rankings.csv" in output_paths
    assert tmp_path / "risk_top_movers.csv" not in output_paths
    assert any(
        "prior-period notional delta values unavailable or invalid" in warning
        for warning in warnings
    )
    assert any(
        "prior-period position delta values unavailable or invalid" in warning
        for warning in warnings
    )
    assert any("risk_top_movers.csv skipped" in warning for warning in warnings)


def test_write_change_attribution_outputs_writes_markdown_and_csv(tmp_path: Path) -> None:
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "Desk A",
                        "Notional": 100.0,
                        "NotionalChange": 10.0,
                    },
                    {
                        "counterparty": "Desk B",
                        "Notional": 80.0,
                        "NotionalChange": -5.0,
                    },
                ]
            )
        }
    }

    output_paths = run_module._write_change_attribution_outputs(
        run_dir=tmp_path,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    csv_path = tmp_path / "change_attribution.csv"
    markdown_path = tmp_path / "change_attribution.md"
    assert output_paths == [csv_path, markdown_path]
    assert csv_path.exists()
    assert markdown_path.exists()
    assert "confidence" in csv_path.read_text(encoding="utf-8")
    assert "High" in markdown_path.read_text(encoding="utf-8")
    assert warnings == []


def test_write_change_attribution_outputs_skips_when_notional_delta_unavailable(
    tmp_path: Path,
) -> None:
    warnings: list[str] = []
    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(records=[{"counterparty": "Desk A", "Notional": 100.0}])
        }
    }

    output_paths = run_module._write_change_attribution_outputs(
        run_dir=tmp_path,
        parsed_by_variant=parsed_by_variant,
        warnings=warnings,
    )

    assert output_paths == []
    assert not (tmp_path / "change_attribution.csv").exists()
    assert not (tmp_path / "change_attribution.md").exists()
    assert any("change_attribution skipped" in warning for warning in warnings)


def test_run_pipeline_writes_risk_outputs_when_proxy_inputs_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "config.yml"
    for required_file in (
        "all.xlsx",
        "ex.xlsx",
        "trend.xlsx",
        "hist-all.xlsx",
        "hist-ex.xlsx",
        "hist-trend.xlsx",
        "monthly.pptx",
    ):
        (tmp_path / required_file).write_text("fixture", encoding="utf-8")
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {tmp_path / 'all.xlsx'}",
                f"mosers_ex_trend_xlsx: {tmp_path / 'ex.xlsx'}",
                f"mosers_trend_xlsx: {tmp_path / 'trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {tmp_path / 'hist-all.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {tmp_path / 'hist-ex.xlsx'}",
                f"hist_llc_3yr_xlsx: {tmp_path / 'hist-trend.xlsx'}",
                f"monthly_pptx: {tmp_path / 'monthly.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    parsed_by_variant = {
        "all_programs": {
            "totals": _FakeDataFrame(
                records=[
                    {
                        "counterparty": "A",
                        "Notional": 100.0,
                        "AnnualizedVolatility": 0.2,
                        "NotionalChange": 20.0,
                        "PositionUSD": 200.0,
                        "Vol": 0.1,
                        "PositionUSDChange": 40.0,
                    }
                ]
            ),
            "futures": _FakeDataFrame(
                records=[
                    {
                        "account": "account-a",
                        "description": "desc",
                        "class": "class-a",
                        "fcm": "fcm-a",
                        "clearing_house": "ch-a",
                        "notional": 1.0,
                    }
                ]
            ),
        },
        "ex_trend": {
            "totals": _FakeDataFrame(
                records=[],
                columns=["counterparty", "Notional", "NotionalChange"],
            ),
            "futures": _FakeDataFrame(
                records=[],
                columns=["account", "description", "class", "fcm", "clearing_house", "notional"],
            ),
        },
        "trend": {
            "totals": _FakeDataFrame(
                records=[],
                columns=["counterparty", "Notional", "NotionalChange"],
            ),
            "futures": _FakeDataFrame(
                records=[],
                columns=["account", "description", "class", "fcm", "clearing_house", "notional"],
            ),
        },
    }

    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _with_cprs_ch(parsed_by_variant)
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._run_reconciliation_checks",
        lambda *, run_dir, config, parsed_by_variant, warnings: None,
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        ),
    )

    run_dir = run_pipeline(config_path)

    assert (run_dir / "risk_rankings.csv").exists()
    assert (run_dir / "risk_top_movers.csv").exists()
    with (run_dir / "risk_rankings.csv").open("r", encoding="utf-8", newline="") as stream:
        ranking_rows = list(csv.DictReader(stream))
    assert {row["formula"] for row in ranking_rows} == {
        "Notional * AnnualizedVolatility",
        "PositionUSD * Vol",
    }
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    notional_summary = manifest["risk_proxy_summary"]["by_variant"]["all_programs"][
        "risk_proxy_notional_annualized_volatility"
    ]
    assert notional_summary["status"] == "computed"
    assert notional_summary["delta_source_column"] == "NotionalChange"


def test_run_pipeline_writes_limit_breaches_csv_when_breaches_exist(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir(parents=True, exist_ok=True)
    limits_path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "limits:",
                "  - entity_type: counterparty",
                "    entity_name: citibank",
                "    limit_value: 250000000",
                "    limit_kind: absolute_notional",
                "    severity: fail",
                "    notes: Single-name risk limit.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _use_limit_config_path(monkeypatch, limits_path)

    totals = _FakeDataFrame(
        records=[
            {
                "counterparty": "Citibank",
                "Notional": 300_000_000.0,
                "NotionalChange": 10_000_000.0,
            }
        ]
    )
    futures = _FakeDataFrame(
        records=[
            {
                "account": "acct-1",
                "description": "desc",
                "class": "Treasury",
                "fcm": "fcm-a",
                "clearing_house": "ch-a",
                "notional": 50_000_000.0,
            }
        ]
    )
    parsed = {
        "all_programs": {"totals": totals, "futures": futures},
        "ex_trend": {"totals": totals, "futures": futures},
        "trend": {"totals": totals, "futures": futures},
    }
    monkeypatch.setattr("counter_risk.pipeline.run._parse_inputs", lambda _: _with_cprs_ch(parsed))
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )

    with pytest.raises(RuntimeError, match="Fail-severity limit breach"):
        run_pipeline(config_path)

    run_dir = tmp_path / "runs" / "2025-12-31"

    limit_breaches_path = run_dir / "limit_breaches.csv"
    assert limit_breaches_path.exists()
    content = limit_breaches_path.read_text(encoding="utf-8")
    assert (
        "entity_type,entity_name,limit_kind,severity,actual_value,limit_value,breach_amount,notes"
        in content
    )
    assert "counterparty,citibank,absolute_notional,fail" in content
    assert "Single-name risk limit." in content

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "limit_breaches.csv" in manifest["output_paths"]
    assert manifest["limit_breach_summary"]["has_breaches"] is True
    csv_rows = [line for line in content.splitlines() if line.strip()]
    breach_row_count = max(0, len(csv_rows) - 1)
    assert breach_row_count >= 1
    assert manifest["limit_breach_summary"]["breach_count"] == breach_row_count
    assert manifest["limit_breach_summary"]["max_severity"] == "fail"
    assert manifest["limit_breach_summary"]["warning_breach_count"] == 0
    assert manifest["limit_breach_summary"]["fail_breach_count"] == breach_row_count
    assert manifest["limit_breach_summary"]["report_path"] == "limit_breaches.csv"
    assert "limit_breaches.csv" in manifest["limit_breach_summary"]["warning_banner"]
    assert "fail limit" in manifest["limit_breach_summary"]["warning_banner"]
    assert any(
        "Limit breach summary:" in warning and "limit_breaches.csv" in warning
        for warning in manifest["warnings"]
    )
    assert manifest["data_quality"]["overall_status"] == "fail"
    summary_text = (run_dir / "DATA_QUALITY_SUMMARY.txt").read_text(encoding="utf-8")
    assert "Overall status: FAIL (RED)" in summary_text
    assert "Do not send" in summary_text


def test_run_pipeline_limit_breach_summary_uses_warning_severity_when_no_fail_breaches(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir(parents=True, exist_ok=True)
    limits_path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "limits:",
                "  - entity_type: counterparty",
                "    entity_name: citibank",
                "    limit_value: 250000000",
                "    limit_kind: absolute_notional",
                "    severity: warning",
                "    notes: Warning-only threshold for review.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _use_limit_config_path(monkeypatch, limits_path)

    totals = _FakeDataFrame(
        records=[
            {
                "counterparty": "Citibank",
                "Notional": 300_000_000.0,
                "NotionalChange": 10_000_000.0,
            }
        ]
    )
    futures = _FakeDataFrame(
        records=[
            {
                "account": "acct-1",
                "description": "desc",
                "class": "Treasury",
                "fcm": "fcm-a",
                "clearing_house": "ch-a",
                "notional": 50_000_000.0,
            }
        ]
    )
    parsed = {
        "all_programs": {"totals": totals, "futures": futures},
        "ex_trend": {"totals": totals, "futures": futures},
        "trend": {"totals": totals, "futures": futures},
    }
    monkeypatch.setattr("counter_risk.pipeline.run._parse_inputs", lambda _: _with_cprs_ch(parsed))
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )

    run_dir = run_pipeline(config_path)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["limit_breach_summary"]["has_breaches"] is True
    assert manifest["limit_breach_summary"]["max_severity"] == "warning"
    assert manifest["limit_breach_summary"]["warning_breach_count"] == 1
    assert manifest["limit_breach_summary"]["fail_breach_count"] == 0
    assert "warning limit breach detected" in manifest["limit_breach_summary"]["warning_banner"]
    assert any(
        "Limit breach summary:" in warning and "warning limit breach detected" in warning
        for warning in manifest["warnings"]
    )


def test_run_pipeline_invalid_limits_config_fails_during_limit_breach_stage(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir(parents=True, exist_ok=True)
    limits_path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "limits:",
                "  - entity_type: counterparty",
                "    entity_name: citibank",
                "    limit_kind: absolute_notional",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _use_limit_config_path(monkeypatch, limits_path)

    parsed = _minimal_parsed_by_variant()
    monkeypatch.setattr("counter_risk.pipeline.run._parse_inputs", lambda _: _with_cprs_ch(parsed))
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )

    with pytest.raises(RuntimeError, match="Pipeline failed during limit breach stage"):
        run_pipeline(config_path)


def test_run_pipeline_warns_on_missing_limit_entities_by_default(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir(parents=True, exist_ok=True)
    limits_path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "strict_missing_entities: false",
                "limits:",
                "  - entity_type: counterparty",
                "    entity_name: not_present_counterparty",
                "    limit_value: 250000000",
                "    limit_kind: absolute_notional",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _use_limit_config_path(monkeypatch, limits_path)

    totals = _FakeDataFrame(
        records=[
            {
                "counterparty": "Citibank",
                "Notional": 200_000_000.0,
                "NotionalChange": 10_000_000.0,
            }
        ]
    )
    futures = _FakeDataFrame(
        records=[
            {
                "account": "acct-1",
                "description": "desc",
                "class": "Treasury",
                "fcm": "fcm-a",
                "clearing_house": "ch-a",
                "notional": 50_000_000.0,
            }
        ]
    )
    parsed = {
        "all_programs": {"totals": totals, "futures": futures},
        "ex_trend": {"totals": totals, "futures": futures},
        "trend": {"totals": totals, "futures": futures},
    }
    monkeypatch.setattr("counter_risk.pipeline.run._parse_inputs", lambda _: _with_cprs_ch(parsed))
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )

    run_dir = run_pipeline(config_path)

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "limit_breaches.csv" not in manifest["output_paths"]
    assert manifest["limit_breach_summary"] == {
        "has_breaches": False,
        "breach_count": 0,
        "max_severity": None,
        "warning_breach_count": 0,
        "fail_breach_count": 0,
        "report_path": None,
        "warning_banner": None,
    }
    assert any(
        "Limit check warning: configured limit entities missing from exposure data" in warning
        for warning in manifest["warnings"]
    )
    assert any(
        "counterparty:not_present_counterparty" in warning for warning in manifest["warnings"]
    )
    assert all("Limit breach summary:" not in warning for warning in manifest["warnings"])


def test_run_pipeline_strict_missing_limit_entities_fails(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir(parents=True, exist_ok=True)
    limits_path.write_text(
        "\n".join(
            [
                "schema_version: 1",
                "strict_missing_entities: true",
                "limits:",
                "  - entity_type: counterparty",
                "    entity_name: not_present_counterparty",
                "    limit_value: 250000000",
                "    limit_kind: absolute_notional",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _use_limit_config_path(monkeypatch, limits_path)

    totals = _FakeDataFrame(
        records=[
            {
                "counterparty": "Citibank",
                "Notional": 200_000_000.0,
                "NotionalChange": 10_000_000.0,
            }
        ]
    )
    futures = _FakeDataFrame(
        records=[
            {
                "account": "acct-1",
                "description": "desc",
                "class": "Treasury",
                "fcm": "fcm-a",
                "clearing_house": "ch-a",
                "notional": 50_000_000.0,
            }
        ]
    )
    parsed = {
        "all_programs": {"totals": totals, "futures": futures},
        "ex_trend": {"totals": totals, "futures": futures},
        "trend": {"totals": totals, "futures": futures},
    }
    monkeypatch.setattr("counter_risk.pipeline.run._parse_inputs", lambda _: _with_cprs_ch(parsed))
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )

    with pytest.raises(RuntimeError, match="Pipeline failed during limit breach stage"):
        run_pipeline(config_path)


def test_run_pipeline_generates_all_programs_mosers_from_raw_nisa_input(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"raw_nisa_all_programs_xlsx: {fixtures / 'NISA Monthly All Programs - Raw.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Keep the raw-NISA generation path real, but stub downstream heavy stages
    # that are covered by dedicated integration tests.
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        ),
    )

    run_dir = run_pipeline(config_path)

    generated_mosers_output = run_dir / "all_programs-mosers-input.xlsx"
    assert generated_mosers_output.exists()

    from openpyxl import load_workbook

    workbook = load_workbook(generated_mosers_output, read_only=True, data_only=True)
    try:
        assert workbook.sheetnames == ["CPRS - CH", "CPRS - FCM"]
    finally:
        workbook.close()

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "raw_nisa_all_programs_xlsx" in manifest["input_hashes"]
    assert "Generated All Programs MOSERS workbook from raw NISA input" in manifest["warnings"]


def test_mosers_layout_overflow_is_reported_in_pipeline_manifest(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openpyxl import load_workbook

    fixtures = Path("tests/fixtures")
    raw_nisa_path = tmp_path / "raw_with_overflow.xlsx"
    raw_workbook = load_workbook(fixtures / "raw_nisa_all_programs.xlsx")
    try:
        raw_sheet = raw_workbook["Raw Data"]
        stop_row = raw_sheet.max_row
        raw_sheet.insert_rows(stop_row, amount=13)
        for index in range(13):
            raw_sheet[f"B{stop_row + index}"] = f"Extra Counterparty {index + 1}"
            raw_sheet[f"K{stop_row + index}"] = 100.0
        raw_workbook.save(raw_nisa_path)
    finally:
        raw_workbook.close()

    config = WorkflowConfig(
        as_of_date=date(2025, 12, 31),
        raw_nisa_all_programs_xlsx=raw_nisa_path,
        mosers_ex_trend_xlsx=fixtures
        / "MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx",
        mosers_trend_xlsx=fixtures / "MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx",
        hist_all_programs_3yr_xlsx=fixtures
        / "Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx",
        hist_ex_llc_3yr_xlsx=fixtures / "Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx",
        hist_llc_3yr_xlsx=fixtures / "Historical Counterparty Risk Graphs - LLC 3 Year.xlsx",
        monthly_pptx=fixtures / "Monthly Counterparty Exposure Report.pptx",
        output_root=tmp_path / "runs",
    )
    monkeypatch.setattr(run_module, "load_config", lambda _: config)
    monkeypatch.setattr(run_module, "_collect_source_report_dates", lambda **_: [])
    monkeypatch.setattr(run_module, "_collect_cprs_header_candidates", lambda **_: [])
    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: _minimal_parsed_by_variant())
    monkeypatch.setattr(run_module, "_run_reconciliation_checks", lambda **_: {})
    monkeypatch.setattr(run_module, "_update_historical_outputs", lambda **_: [])
    monkeypatch.setattr(run_module, "_call_write_outputs", lambda **_: [])

    run_dir = run_pipeline(tmp_path / "config.yml", output_dir=tmp_path / "run")

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    findings = [
        finding
        for finding in manifest["data_quality"]["findings"]
        if finding["code"] == MOSERS_LAYOUT_OVERFLOW
    ]
    assert len(findings) == 2
    warnings_by_sheet = {
        warning["sheet"]: warning
        for warning in manifest["warnings_structured"]
        if warning.get("code") == MOSERS_LAYOUT_OVERFLOW
    }
    for finding, sheet, marker, dropped_count, slot_limit in (
        (findings[0], "CPRS - CH", "Goldman Sachs", 3, 11),
        (findings[1], "CPRS - FCM", "Total by Counterparty/ FCM", 2, 12),
    ):
        assert finding["severity"] == "warn"
        assert finding["category"] == "output_generation"
        assert "all_programs" in finding["message"]
        assert sheet in finding["message"]
        assert marker in finding["message"]
        assert f"dropped {dropped_count} counterparty" in finding["message"]
        assert f"{slot_limit} slots" in finding["message"]
        assert warnings_by_sheet[sheet] == {
            "code": MOSERS_LAYOUT_OVERFLOW,
            "message": finding["message"],
            "variant": "all_programs",
            "sheet": sheet,
            "section_marker": marker,
            "dropped_count": dropped_count,
            "slot_limit": slot_limit,
        }
    assert manifest["data_quality"]["overall_status"] == "warn"
    assert (
        sum(
            1
            for warning in manifest["warnings_structured"]
            if warning.get("code") == MOSERS_LAYOUT_OVERFLOW
        )
        == 2
    )

    generated_mosers_output = run_dir / "all_programs-mosers-input.xlsx"
    assert generated_mosers_output.is_file()
    generated_workbook = load_workbook(generated_mosers_output, read_only=True, data_only=True)
    try:
        fcm_sheet = generated_workbook["CPRS - FCM"]
        marker_key = "total by counterparty/ fcm"
        marker_row: int | None = None
        for row_number in range(1, int(fcm_sheet.max_row) + 1):
            cell_value = fcm_sheet[f"C{row_number}"].value
            normalized = " ".join(str(cell_value or "").split()).strip().casefold()
            if marker_key in normalized:
                marker_row = row_number
                break
        assert marker_row is not None
        fcm_counterparties = [
            str(fcm_sheet[f"C{marker_row + offset}"].value)
            for offset in range(1, 13)
            if fcm_sheet[f"C{marker_row + offset}"].value not in (None, "")
        ]
    finally:
        generated_workbook.close()
    assert fcm_counterparties
    assert len(fcm_counterparties) == 12
    assert "Extra Counterparty 12" not in fcm_counterparties
    assert "Extra Counterparty 13" not in fcm_counterparties


def test_run_pipeline_generates_ex_trend_and_trend_mosers_from_raw_nisa_inputs(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"raw_nisa_ex_trend_xlsx: {fixtures / 'NISA Monthly Ex Trend - Raw.xlsx'}",
                f"raw_nisa_trend_xlsx: {fixtures / 'NISA Monthly Trend - Raw.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        ),
    )

    run_dir = run_pipeline(config_path)

    for variant in ("ex_trend", "trend"):
        generated_mosers_output = run_dir / f"{variant}-mosers-input.xlsx"
        assert generated_mosers_output.exists()

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert "raw_nisa_ex_trend_xlsx" in manifest["input_hashes"]
    assert "raw_nisa_trend_xlsx" in manifest["input_hashes"]
    assert "Generated Ex Trend MOSERS workbook from raw NISA input" in manifest["warnings"]
    assert "Generated Trend MOSERS workbook from raw NISA input" in manifest["warnings"]


def test_run_pipeline_raw_nisa_generation_produces_parseable_non_vba_workbooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"raw_nisa_all_programs_xlsx: {fixtures / 'NISA Monthly All Programs - Raw.xlsx'}",
                f"raw_nisa_ex_trend_xlsx: {fixtures / 'NISA Monthly Ex Trend - Raw.xlsx'}",
                f"raw_nisa_trend_xlsx: {fixtures / 'NISA Monthly Trend - Raw.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        run_module,
        "_run_reconciliation_checks",
        lambda *, run_dir, config, parsed_by_variant, warnings: None,
    )
    monkeypatch.setattr(
        run_module,
        "_compute_metrics",
        lambda parsed_by_variant: ({}, {}),
    )
    monkeypatch.setattr(
        run_module,
        "_compute_and_write_concentration_metrics",
        lambda *, parsed_by_variant, run_dir: [],
    )
    monkeypatch.setattr(
        run_module,
        "_update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        run_module,
        "_write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        ),
    )

    run_dir = run_pipeline(config_path)

    for variant in ("all_programs", "ex_trend", "trend"):
        workbook_path = run_dir / f"{variant}-mosers-input.xlsx"
        assert workbook_path.exists()

        totals_df = parse_fcm_totals(workbook_path)
        futures_df = parse_futures_detail(workbook_path)
        assert not totals_df.empty or not futures_df.empty
        assert list(totals_df.columns) == list(run_module._EXPECTED_TOTAL_COLUMN_ORDER)
        assert list(futures_df.columns) == list(run_module._EXPECTED_FUTURES_COLUMN_ORDER)

        with zipfile.ZipFile(workbook_path) as workbook_archive:
            archive_members = {member.casefold() for member in workbook_archive.namelist()}
        assert "xl/vbaproject.bin" not in archive_members


def test_prepare_runtime_config_generates_raw_nisa_mosers_output_at_pipeline_input_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    raw_nisa = tmp_path / "raw.xlsx"
    raw_nisa.write_text("raw", encoding="utf-8")
    ex_trend = tmp_path / "ex.xlsx"
    ex_trend.write_text("ex", encoding="utf-8")
    trend = tmp_path / "trend.xlsx"
    trend.write_text("trend", encoding="utf-8")
    hist_all = tmp_path / "hist_all.xlsx"
    hist_all.write_text("hist_all", encoding="utf-8")
    hist_ex = tmp_path / "hist_ex.xlsx"
    hist_ex.write_text("hist_ex", encoding="utf-8")
    hist_trend = tmp_path / "hist_trend.xlsx"
    hist_trend.write_text("hist_trend", encoding="utf-8")
    monthly_pptx = tmp_path / "monthly.pptx"
    monthly_pptx.write_text("ppt", encoding="utf-8")

    generated_calls: list[dict[str, Any]] = []
    parser_contract_validation_calls: list[dict[str, Any]] = []

    def _fake_generate_mosers_workbook(
        *,
        raw_nisa_path: Path,
        output_path: Path,
        as_of_date: date,
        overflows: list[MosersLayoutOverflow],
    ) -> Path:
        generated_calls.append(
            {
                "raw_nisa_path": raw_nisa_path,
                "output_path": output_path,
                "as_of_date": as_of_date,
            }
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"generated-workbook")
        return output_path

    monkeypatch.setattr(run_module, "generate_mosers_workbook", _fake_generate_mosers_workbook)
    monkeypatch.setattr(
        run_module, "generate_mosers_workbook_ex_trend", _fake_generate_mosers_workbook
    )
    monkeypatch.setattr(
        run_module, "generate_mosers_workbook_trend", _fake_generate_mosers_workbook
    )
    monkeypatch.setattr(
        run_module,
        "_validate_milestone_one_parser_contract",
        lambda *, workbook_path, variant: parser_contract_validation_calls.append(
            {
                "workbook_path": workbook_path,
                "variant": variant,
            }
        ),
    )

    config = WorkflowConfig(
        as_of_date=date(2025, 12, 31),
        raw_nisa_all_programs_xlsx=raw_nisa,
        raw_nisa_ex_trend_xlsx=ex_trend,
        raw_nisa_trend_xlsx=trend,
        mosers_all_programs_xlsx=None,
        mosers_ex_trend_xlsx=None,
        mosers_trend_xlsx=None,
        hist_all_programs_3yr_xlsx=hist_all,
        hist_ex_llc_3yr_xlsx=hist_ex,
        hist_llc_3yr_xlsx=hist_trend,
        monthly_pptx=monthly_pptx,
        output_root=tmp_path / "runs",
    )
    warnings: list[str] = []
    mosers_warnings: list[dict[str, object]] = []

    runtime_config = run_module._prepare_runtime_config(
        config=config,
        run_dir=run_dir,
        as_of_date=date(2025, 12, 31),
        warnings=warnings,
        mosers_warnings=mosers_warnings,
    )

    expected_canonical_paths = {
        "all_programs": run_dir / "all_programs-mosers-input.xlsx",
        "ex_trend": run_dir / "ex_trend-mosers-input.xlsx",
        "trend": run_dir / "trend-mosers-input.xlsx",
    }
    expected_raw_paths = {
        "all_programs": raw_nisa,
        "ex_trend": ex_trend,
        "trend": trend,
    }

    assert generated_calls == [
        {
            "raw_nisa_path": expected_raw_paths["all_programs"],
            "output_path": expected_canonical_paths["all_programs"],
            "as_of_date": date(2025, 12, 31),
        },
        {
            "raw_nisa_path": expected_raw_paths["ex_trend"],
            "output_path": expected_canonical_paths["ex_trend"],
            "as_of_date": date(2025, 12, 31),
        },
        {
            "raw_nisa_path": expected_raw_paths["trend"],
            "output_path": expected_canonical_paths["trend"],
            "as_of_date": date(2025, 12, 31),
        },
    ]
    for variant in ("all_programs", "ex_trend", "trend"):
        canonical_path = expected_canonical_paths[variant]
        assert canonical_path.exists()

    assert parser_contract_validation_calls == [
        {
            "workbook_path": expected_canonical_paths["all_programs"],
            "variant": "all_programs",
        },
        {
            "workbook_path": expected_canonical_paths["ex_trend"],
            "variant": "ex_trend",
        },
        {
            "workbook_path": expected_canonical_paths["trend"],
            "variant": "trend",
        },
    ]
    assert runtime_config.mosers_all_programs_xlsx == expected_canonical_paths["all_programs"]
    assert runtime_config.mosers_ex_trend_xlsx == expected_canonical_paths["ex_trend"]
    assert runtime_config.mosers_trend_xlsx == expected_canonical_paths["trend"]
    assert "Generated All Programs MOSERS workbook from raw NISA input" in warnings
    assert "Generated Ex Trend MOSERS workbook from raw NISA input" in warnings
    assert "Generated Trend MOSERS workbook from raw NISA input" in warnings
    assert not mosers_warnings


def test_validate_milestone_one_parser_contract_raises_when_generated_totals_columns_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbook_path = tmp_path / "generated.xlsx"
    workbook_path.write_bytes(b"placeholder")

    monkeypatch.setattr(
        run_module,
        "parse_fcm_totals",
        lambda _: _FakeDataFrame(columns=["counterparty", "Notional"]),
    )
    monkeypatch.setattr(
        run_module,
        "parse_futures_detail",
        lambda _: _FakeDataFrame(columns=list(run_module._EXPECTED_FUTURES_COLUMN_ORDER)),
    )

    with pytest.raises(ValueError, match="totals parser contract"):
        run_module._validate_milestone_one_parser_contract(
            workbook_path=workbook_path,
            variant="all_programs",
        )


def _write_valid_config(tmp_path: Path, output_root: Path) -> Path:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {output_root}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return config_path


def test_run_pipeline_wraps_parse_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")

    def _boom(_: dict[str, Path]) -> dict[str, dict[str, Any]]:
        raise ValueError("bad parser input")

    monkeypatch.setattr("counter_risk.pipeline.run._parse_inputs", _boom)

    with pytest.raises(RuntimeError, match="Pipeline failed during parse stage") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "bad parser input" in str(exc_info.value.__cause__)


def test_run_pipeline_fails_when_as_of_date_is_not_derivable(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixtures = Path("tests/fixtures")
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {tmp_path / 'runs'}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._collect_cprs_header_candidates", lambda config: []
    )

    with pytest.raises(
        RuntimeError, match="Pipeline failed during date derivation stage"
    ) as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "Unable to derive as_of_date" in str(exc_info.value.__cause__)


def test_run_pipeline_wraps_parse_validation_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")

    malformed = {
        "all_programs": {
            "totals": _FakeDataFrame(records=[{"counterparty": "A", "Notional": 1.0}]),
            "futures": _FakeDataFrame(records=[]),
        },
        "ex_trend": {
            "totals": _FakeDataFrame(records=[{"counterparty": "B", "Notional": 2.0}]),
            "futures": _FakeDataFrame(records=[]),
        },
        "trend": {
            "totals": _FakeDataFrame(records=[]),
            "futures": _FakeDataFrame(records=[{"account": "Acct"}]),
        },
    }

    def _bad_parse(_: dict[str, Path]) -> dict[str, dict[str, Any]]:
        # This test targets the missing-required-COLUMNS error, so the payload must
        # still satisfy the missing-SECTIONS check -- otherwise that fires first and
        # masks the failure under test.
        return _with_cprs_ch(malformed)

    monkeypatch.setattr("counter_risk.pipeline.run._parse_inputs", _bad_parse)

    with pytest.raises(RuntimeError, match="Pipeline failed during parse stage") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "missing required columns" in str(exc_info.value.__cause__)


def test_run_pipeline_warn_mode_writes_mapping_updates_and_completes(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "\n".join(
            [
                "reconciliation:",
                "  fail_policy: warn",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._extract_historical_series_headers_by_sheet",
        lambda _: {"Total": ("Legacy Counterparty",)},
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        ),
    )

    run_dir = run_pipeline(config_path)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    mapping_updates = run_dir / "NEEDS_MAPPING_UPDATES.txt"

    assert mapping_updates.exists()
    text = mapping_updates.read_text(encoding="utf-8")
    assert "run_identifier: 2025-12-31" in text
    assert "fail_policy: warn" in text
    assert "missing_from_historical_headers" in text
    assert any("Reconciliation summary:" in warning for warning in manifest["warnings"])
    assert manifest["reconciliation_results"]["status"] == "failed"
    assert manifest["reconciliation_results"]["total_gap_count"] > 0
    assert manifest["unmatched_mappings"]["count"] > 0
    assert "all_programs" in manifest["unmatched_mappings"]["by_variant"]


def test_run_pipeline_strict_mode_fails_when_reconciliation_has_gaps(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "\n".join(
            [
                "reconciliation:",
                "  fail_policy: strict",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._extract_historical_series_headers_by_sheet",
        lambda _: {"Total": ("Legacy Counterparty",)},
    )
    historical_called = False
    outputs_called = False

    def _unexpected_historical(**_: Any) -> list[Path]:
        nonlocal historical_called
        historical_called = True
        return []

    def _unexpected_outputs(**_: Any) -> tuple[list[Path], run_module.PptProcessingResult]:
        nonlocal outputs_called
        outputs_called = True
        return (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        )

    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs", _unexpected_historical
    )
    monkeypatch.setattr("counter_risk.pipeline.run._write_outputs", _unexpected_outputs)

    with pytest.raises(RuntimeError, match="Pipeline failed during parse stage") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, UnmappedCounterpartyError)
    assert "Unmapped normalized counterparty" in str(exc_info.value.__cause__)
    assert "Operator action: update counterparty mappings for this month and rerun." in str(
        exc_info.value
    )
    assert "Unmatched counterparty 'Counterparty A'" in str(exc_info.value)
    assert historical_called is False
    assert outputs_called is False


def test_run_pipeline_strict_mode_reconciliation_failure_uses_operator_message(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + "\n".join(
            [
                "reconciliation:",
                "  fail_policy: strict",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )

    def _boom(
        *,
        run_dir: Path,
        config: Any,
        parsed_by_variant: dict[str, dict[str, Any]],
        warnings: list[str],
    ) -> dict[str, Any]:
        _ = (run_dir, config, parsed_by_variant, warnings)
        raise ValueError(
            "Reconciliation strict mode failed due to missing/unmapped series; gap_count=2"
        )

    monkeypatch.setattr("counter_risk.pipeline.run._run_reconciliation_checks", _boom)

    with pytest.raises(RuntimeError, match="Pipeline failed during parse stage") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "reconcile source totals/class breakdown values" in str(exc_info.value)
    assert "gap_count=2" in str(exc_info.value)


def test_run_pipeline_wraps_output_write_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )

    def _boom(*, run_dir: Path, config: Any, as_of_date: date, warnings: list[str]) -> list[Path]:
        _ = (run_dir, config, as_of_date, warnings)
        raise OSError("disk full")

    monkeypatch.setattr("counter_risk.pipeline.run._write_outputs", _boom)

    with pytest.raises(RuntimeError, match="Pipeline failed during output write stage") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, OSError)
    assert "disk full" in str(exc_info.value.__cause__)


def test_run_pipeline_wraps_input_validation_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")

    def _boom(_: dict[str, Path]) -> None:
        raise FileNotFoundError("missing source workbook")

    monkeypatch.setattr("counter_risk.pipeline.run._validate_input_files", _boom)

    with pytest.raises(
        RuntimeError, match="Pipeline failed during input validation stage"
    ) as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, FileNotFoundError)
    assert "missing source workbook" in str(exc_info.value.__cause__)
    assert "Operator action: verify configured input file paths are accessible." in str(
        exc_info.value
    )


def test_run_pipeline_input_validation_uses_missing_required_operator_message(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")

    monkeypatch.setattr(
        "counter_risk.pipeline.run._build_missing_inputs_summary",
        lambda *, config, input_paths: {
            "required": list(run_module._REQUIRED_INPUT_FIELDS),
            "missing_required": ["monthly_pptx", "hist_llc_3yr_xlsx"],
            "optional_missing": [],
            "is_complete": False,
        },
    )

    def _boom(_: dict[str, Path]) -> None:
        raise FileNotFoundError("missing source workbook")

    monkeypatch.setattr("counter_risk.pipeline.run._validate_input_files", _boom)

    with pytest.raises(
        RuntimeError, match="Pipeline failed during input validation stage"
    ) as exc_info:
        run_pipeline(config_path)

    assert "Operator action: verify required input files are present and paths are correct." in str(
        exc_info.value
    )
    assert "monthly_pptx -> " in str(exc_info.value)


def test_build_missing_input_operator_message_with_missing_required_paths(tmp_path: Path) -> None:
    message = run_module._build_missing_input_operator_message(
        missing_inputs={"missing_required": ["monthly_pptx", "hist_llc_3yr_xlsx"]},
        input_paths={
            "monthly_pptx": tmp_path / "monthly.pptx",
            "hist_llc_3yr_xlsx": tmp_path / "hist_trend.xlsx",
        },
    )

    assert (
        "Operator action: verify required input files are present and paths are correct." in message
    )
    assert f"monthly_pptx -> {tmp_path / 'monthly.pptx'}" in message
    assert f"hist_llc_3yr_xlsx -> {tmp_path / 'hist_trend.xlsx'}" in message


def test_build_missing_input_operator_message_without_missing_required_paths() -> None:
    message = run_module._build_missing_input_operator_message(
        missing_inputs={"missing_required": []},
        input_paths={},
    )

    assert message == "Operator action: verify configured input file paths are accessible."


def test_build_unmatched_mappings_operator_message_with_sheet_context() -> None:
    message = run_module._build_unmatched_mappings_operator_message(
        UnmappedCounterpartyError(
            normalized_counterparty="ACME LTD",
            raw_counterparty="Acme Ltd.",
            sheet="Total",
        )
    )

    assert "Operator action: update counterparty mappings for this month and rerun." in message
    assert "Unmatched counterparty 'Acme Ltd.'" in message
    assert "normalized to 'ACME LTD'" in message
    assert "worksheet 'Total'" in message


def test_build_parse_stage_operator_message_returns_empty_for_non_unmapped_errors() -> None:
    assert run_module._build_parse_stage_operator_message(ValueError("bad parse")) == ""


def test_build_parse_stage_operator_message_uses_nested_unmapped_counterparty_error() -> None:
    nested = RuntimeError("outer")
    nested.__cause__ = UnmappedCounterpartyError(
        normalized_counterparty="ACME LTD",
        raw_counterparty="Acme Ltd.",
        sheet=None,
    )

    message = run_module._build_parse_stage_operator_message(nested)

    assert "Operator action: update counterparty mappings for this month and rerun." in message
    assert "Unmatched counterparty 'Acme Ltd.'" in message


def test_build_parse_stage_operator_message_uses_reconciliation_failure_error() -> None:
    message = run_module._build_parse_stage_operator_message(
        ValueError("Reconciliation strict mode failed due to missing/unmapped series; gap_count=3")
    )

    assert "Operator action: reconcile source totals/class breakdown values" in message
    assert "gap_count=3" in message


def test_run_pipeline_wraps_compute_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )

    def _boom(
        _: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        raise ValueError("bad compute inputs")

    monkeypatch.setattr("counter_risk.pipeline.run._compute_metrics", _boom)

    with pytest.raises(RuntimeError, match="Pipeline failed during compute stage") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "bad compute inputs" in str(exc_info.value.__cause__)


def test_run_pipeline_wraps_historical_update_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )

    def _boom(
        *,
        run_dir: Path,
        config: Any,
        parsed_by_variant: dict[str, dict[str, Any]],
        as_of_date: date,
        formatting_profile: str,
        warnings: list[str],
        class_breakdown_sources: dict[str, str],
    ) -> list[Path]:
        _ = (
            run_dir,
            config,
            parsed_by_variant,
            as_of_date,
            formatting_profile,
            warnings,
            class_breakdown_sources,
        )
        raise OSError("historical workbook write failed")

    monkeypatch.setattr("counter_risk.pipeline.run._update_historical_outputs", _boom)

    with pytest.raises(
        RuntimeError, match="Pipeline failed during historical update stage"
    ) as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, OSError)
    assert "historical workbook write failed" in str(exc_info.value.__cause__)


def test_run_pipeline_wraps_manifest_generation_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        ),
    )

    def _boom(self: Any, *, run_dir: Path, manifest: dict[str, Any]) -> Path:
        _ = (self, run_dir, manifest)
        raise OSError("manifest disk error")

    monkeypatch.setattr("counter_risk.pipeline.run.ManifestBuilder.write", _boom)

    with pytest.raises(
        RuntimeError, match="Pipeline failed during manifest generation stage"
    ) as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, OSError)
    assert "manifest disk error" in str(exc_info.value.__cause__)


def test_run_pipeline_passes_as_of_date_and_parsed_inputs_to_historical_update(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    calls: list[dict[str, Any]] = []

    def _capture(
        *,
        run_dir: Path,
        config: Any,
        parsed_by_variant: dict[str, dict[str, Any]],
        as_of_date: date,
        formatting_profile: str,
        warnings: list[str],
        class_breakdown_sources: dict[str, str],
    ) -> list[Path]:
        _ = (config, formatting_profile)
        calls.append(
            {
                "run_dir": run_dir,
                "variants": sorted(parsed_by_variant.keys()),
                "as_of_date": as_of_date,
                "warnings": warnings,
            }
        )
        return []

    monkeypatch.setattr("counter_risk.pipeline.run._update_historical_outputs", _capture)

    run_dir = run_pipeline(config_path)

    assert run_dir == tmp_path / "runs" / "2025-12-31"
    assert len(calls) == 1
    assert calls[0]["as_of_date"] == date(2025, 12, 31)
    assert calls[0]["variants"] == ["all_programs", "ex_trend", "trend"]


def test_run_pipeline_invokes_ppt_link_refresh(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    seen: dict[str, Path] = {}

    def _refresh(pptx_path: Path) -> bool:
        seen["path"] = pptx_path
        return True

    monkeypatch.setattr("counter_risk.pipeline.run._refresh_ppt_links", _refresh)

    run_dir = run_pipeline(config_path)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))

    assert (
        seen["path"] == run_dir / "Monthly Counterparty Exposure Report (Master) - 2025-12-31.pptx"
    )
    assert "PPT links not refreshed; COM refresh skipped" not in manifest["warnings"]


def test_run_pipeline_ignores_config_output_root_for_run_directory(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(
        tmp_path=tmp_path, output_root=tmp_path / "different-output-root"
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._parse_inputs", lambda _: _minimal_parsed_by_variant()
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._update_historical_outputs",
        lambda *, run_dir, config, parsed_by_variant, as_of_date, formatting_profile, warnings, class_breakdown_sources: [],
    )
    monkeypatch.setattr(
        "counter_risk.pipeline.run._write_outputs",
        lambda *, run_dir, config, as_of_date, warnings: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
        ),
    )

    run_dir = run_pipeline(config_path)

    assert run_dir == tmp_path / "runs" / "2025-12-31"
    assert not (tmp_path / "different-output-root" / "2025-12-31").exists()


def test_run_pipeline_wraps_config_validation_errors_for_output_root_file(
    tmp_path: Path, fake_pandas: None
) -> None:
    output_root_file = tmp_path / "runs"
    output_root_file.write_text("not-a-directory", encoding="utf-8")
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=output_root_file)

    with pytest.raises(RuntimeError, match="Pipeline failed during config validation") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "output_root must be a directory path" in str(exc_info.value.__cause__)


def test_run_pipeline_wraps_config_validation_errors_for_invalid_ppt_extension(
    tmp_path: Path, fake_pandas: None
) -> None:
    fixtures = Path("tests/fixtures")
    output_root = tmp_path / "runs"
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"output_root: {output_root}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="Pipeline failed during config validation") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "Invalid file type for monthly_pptx: expected .pptx" in str(exc_info.value.__cause__)


def test_run_pipeline_wraps_config_load_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "missing.yml"

    def _boom(_: Path) -> Any:
        raise ValueError("config parse failed")

    monkeypatch.setattr("counter_risk.pipeline.run.load_config", _boom)

    with pytest.raises(RuntimeError, match="Pipeline failed during config load") as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "config parse failed" in str(exc_info.value.__cause__)


def test_run_pipeline_wraps_run_directory_setup_errors(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = _write_valid_config(tmp_path=tmp_path, output_root=tmp_path / "runs")

    def _boom(self: Path, parents: bool, exist_ok: bool) -> None:
        _ = (self, parents, exist_ok)
        raise OSError("permission denied")

    monkeypatch.setattr("counter_risk.pipeline.run.Path.mkdir", _boom)

    with pytest.raises(
        RuntimeError, match="Pipeline failed during run directory setup stage"
    ) as exc_info:
        run_pipeline(config_path)

    assert isinstance(exc_info.value.__cause__, OSError)
    assert "permission denied" in str(exc_info.value.__cause__)


def test_merge_historical_workbook_prefers_configured_total_sheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    decoy = _FakeWorksheet("A Decoy")
    decoy.set_value(1, 1, "Date")
    decoy.set_value(1, 2, "Wrong")
    decoy.set_value(1, 3, "Wrong")
    decoy.set_value(2, 1, "2026-01-31")

    target = _FakeWorksheet("Total")
    target.set_value(1, 1, "Date")
    target.set_value(1, 2, "Barclays")
    target.set_value(1, 3, "Citibank")
    target.set_value(2, 1, "2026-01-31")

    workbook = _FakeWorkbook({"A Decoy": decoy, "Total": target})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    run_module._merge_historical_workbook(
        workbook_path=workbook_path,
        variant="all_programs",
        as_of_date=date(2026, 2, 13),
        cprs_ch_records=[{"Notional": 10.0, "Counterparty": "Barclays"}],
        warnings=[],
    )

    assert target.cell(row=3, column=1).value == date(2026, 2, 13)
    assert target.cell(row=3, column=2).value == pytest.approx(10.0)
    assert target.cell(row=3, column=3).value == pytest.approx(0.0)
    assert decoy.cell(row=3, column=1).value is None


def test_merge_historical_workbook_skips_cleanly_for_variant_with_no_sheet_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrecognized variant has no entry in
    ``_HISTORICAL_SHEET_SPECS_BY_VARIANT`` — the update is skipped with a warning
    rather than guessing at a fallback sheet (there is no more "preferred sheet
    with alphabetical fallback" concept; sheets are addressed by exact name)."""
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    alpha = _FakeWorksheet("Alpha")
    alpha.set_value(1, 1, "Date")
    alpha.set_value(1, 2, "Series A")
    alpha.set_value(1, 3, "Series B")
    alpha.set_value(2, 1, "2025-12-31")

    workbook = _FakeWorkbook({"Alpha": alpha})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    warnings: list[str] = []
    run_module._merge_historical_workbook(
        workbook_path=workbook_path,
        variant="unknown_variant",
        as_of_date=date(2026, 2, 13),
        cprs_ch_records=[{"Notional": 20.0, "Counterparty": "Series A"}],
        warnings=warnings,
    )

    assert alpha.cell(row=3, column=1).value is None
    assert workbook.saved_paths == []
    assert any("no sheet mapping" in w for w in warnings)


def test_merge_historical_workbook_updates_every_sheet_for_the_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each variant's spec covers multiple sheets in one call — "Total" (the
    rollup Notional) and "TIPS" (the TIPS-column-only view) must each get their
    own correctly column-matched value from the same cprs_ch_records."""
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    total_sheet = _FakeWorksheet("Total")
    total_sheet.set_value(1, 1, "Date")
    total_sheet.set_value(1, 2, "Barclays")
    total_sheet.set_value(1, 3, "Citibank")
    total_sheet.set_value(2, 1, "2026-01-31")

    tips_sheet = _FakeWorksheet("TIPS")
    tips_sheet.set_value(1, 1, "Date")
    tips_sheet.set_value(1, 2, "Barclays")
    tips_sheet.set_value(1, 3, "Citibank")
    tips_sheet.set_value(2, 1, "2026-01-31")

    workbook = _FakeWorkbook({"Total": total_sheet, "TIPS": tips_sheet})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    run_module._merge_historical_workbook(
        workbook_path=workbook_path,
        variant="all_programs",
        as_of_date=date(2026, 2, 13),
        cprs_ch_records=[
            {"Notional": 100.0, "TIPS": 40.0, "Counterparty": "Barclays"},
            {"Notional": 60.0, "TIPS": 25.0, "Counterparty": "Citibank"},
        ],
        warnings=[],
    )

    assert total_sheet.cell(row=3, column=2).value == pytest.approx(100.0)
    assert total_sheet.cell(row=3, column=3).value == pytest.approx(60.0)
    assert tips_sheet.cell(row=3, column=2).value == pytest.approx(40.0)
    assert tips_sheet.cell(row=3, column=3).value == pytest.approx(25.0)


def test_merge_historical_workbook_raises_when_a_month_would_be_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Appending May directly onto March (skipping April) must fail loudly.

    This is a regression test for a real incident: March-31 was immediately
    followed by May-31 in a chained run because nothing checked for calendar
    continuity, only that dates were increasing. That produced a silent
    2-month gap in every trend chart.
    """
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    total_sheet = _FakeWorksheet("Total")
    total_sheet.set_value(1, 1, "Date")
    total_sheet.set_value(1, 2, "Barclays")
    total_sheet.set_value(2, 1, date(2026, 3, 31))

    workbook = _FakeWorkbook({"Total": total_sheet})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    with pytest.raises(RuntimeError, match="Failed to update historical workbook") as exc_info:
        run_module._merge_historical_workbook(
            workbook_path=workbook_path,
            variant="all_programs",
            as_of_date=date(2026, 5, 31),
            cprs_ch_records=[{"Notional": 10.0, "Counterparty": "Barclays"}],
            warnings=[],
        )

    assert "skip 1 month" in str(exc_info.value.__cause__)
    assert workbook.saved_paths == []


def test_merge_historical_workbook_allows_consecutive_month_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    total_sheet = _FakeWorksheet("Total")
    total_sheet.set_value(1, 1, "Date")
    total_sheet.set_value(1, 2, "Barclays")
    total_sheet.set_value(2, 1, date(2026, 3, 31))

    workbook = _FakeWorkbook({"Total": total_sheet})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    run_module._merge_historical_workbook(
        workbook_path=workbook_path,
        variant="all_programs",
        as_of_date=date(2026, 4, 30),
        cprs_ch_records=[{"Notional": 10.0, "Counterparty": "Barclays"}],
        warnings=[],
    )

    assert total_sheet.cell(row=3, column=1).value == date(2026, 4, 30)
    assert workbook.saved_paths == [workbook_path]


def test_merge_historical_workbook_trims_to_36_month_rolling_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real historical workbook is a rolling 3-year window, maintained via
    periodic manual trims ("every 6 months or so" per the procedures document,
    changed from "since inception" in 2022) -- this pipeline's own chain had
    no equivalent and grew unbounded. Appending a 37th month must drop the
    oldest row so the sheet stays at 36, matching that real convention."""
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    total_sheet = _FakeWorksheet("Total")
    total_sheet.set_value(1, 1, "Date")
    total_sheet.set_value(1, 2, "Barclays")
    # Seed 36 consecutive months: Jan 2023 (row 2) through Dec 2025 (row 37).
    for offset in range(36):
        year = 2023 + (offset // 12)
        month = (offset % 12) + 1
        last_day = calendar.monthrange(year, month)[1]
        total_sheet.set_value(2 + offset, 1, date(year, month, last_day))
        total_sheet.set_value(2 + offset, 2, float(offset))

    workbook = _FakeWorkbook({"Total": total_sheet})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    run_module._merge_historical_workbook(
        workbook_path=workbook_path,
        variant="all_programs",
        as_of_date=date(2026, 1, 31),
        cprs_ch_records=[{"Notional": 999.0, "Counterparty": "Barclays"}],
        warnings=[],
    )

    dated_rows = [
        row
        for row in range(2, total_sheet.max_row + 1)
        if total_sheet.cell(row=row, column=1).value is not None
    ]
    assert len(dated_rows) == 36
    # The oldest row (Jan 2023) was dropped; the second-oldest (Feb 2023) is
    # now first, and the newly appended Jan 2026 row is last.
    assert total_sheet.cell(row=dated_rows[0], column=1).value == date(2023, 2, 28)
    assert total_sheet.cell(row=dated_rows[-1], column=1).value == date(2026, 1, 31)
    assert total_sheet.cell(row=dated_rows[-1], column=2).value == pytest.approx(999.0)


def _historical_dated_row_pairs(worksheet: Any, *, header_row: int = 1) -> list[tuple[Any, Any]]:
    pairs: list[tuple[Any, Any]] = []
    for row_index in range(header_row + 1, int(worksheet.max_row) + 1):
        row_date = run_module._coerce_historical_row_date(
            worksheet.cell(row=row_index, column=1).value
        )
        if row_date is not None:
            pairs.append((row_date, worksheet.cell(row=row_index, column=2).value))
    return pairs


def _legacy_contiguous_trim_non_none_column_a(
    worksheet: Any, *, header_row: int = 1, window_months: int = 36
) -> None:
    """Pre-fix trim: count every non-empty column-A cell and delete one contiguous span."""
    max_row = int(worksheet.max_row)
    non_empty_col_a = [
        row_index
        for row_index in range(header_row + 1, max_row + 1)
        if worksheet.cell(row=row_index, column=1).value is not None
    ]
    excess = len(non_empty_col_a) - window_months
    if excess > 0:
        worksheet.delete_rows(non_empty_col_a[0], excess)


def _build_38_month_historical_with_footer_row(
    *, footer_row: int = 45
) -> tuple[Any, list[date], tuple[str, str]]:
    from openpyxl import Workbook

    worksheet = Workbook().active
    worksheet.append(("Date", "Barclays"))
    footer = ("End of history", "Reporting notes")
    months: list[date] = []
    for offset in range(38):
        year, month = 2023 + offset // 12, 1 + offset % 12
        months.append(date(year, month, calendar.monthrange(year, month)[1]))
        worksheet.append((months[-1], float(offset)))
    worksheet.cell(row=footer_row, column=1, value=footer[0])
    worksheet.cell(row=footer_row, column=2, value=footer[1])
    return worksheet, months, footer


def test_merge_historical_workbook_trims_drops_oldest_dated_rows_preserving_blank_separator() -> (
    None
):
    """38 dated rows plus an internal blank must retain 36 newest months, not 35."""
    from openpyxl import Workbook

    worksheet = Workbook().active
    worksheet.append(("Date", "Barclays"))
    note = ("Source note", "Imported from prior workbook")

    months: list[date] = []
    for offset in range(38):
        year, month = 2023 + offset // 12, 1 + offset % 12
        months.append(date(year, month, calendar.monthrange(year, month)[1]))
        if offset == 1:
            worksheet.append((None, None))
            worksheet.append(note)
        worksheet.append((months[-1], float(offset)))

    run_module._trim_historical_sheet_to_rolling_window(worksheet=worksheet, header_row=1)

    dated_pairs = _historical_dated_row_pairs(worksheet)
    assert len(dated_pairs) == 36
    assert dated_pairs[0][0] == months[2]
    assert dated_pairs[0][1] == pytest.approx(2.0)
    assert dated_pairs[-1][0] == months[-1]
    assert list(worksheet.values)[1:3] == [(None, None), note]


def _build_38_month_historical_with_internal_blank_separator() -> (
    tuple[Any, list[date], tuple[str, str]]
):
    from openpyxl import Workbook

    worksheet = Workbook().active
    worksheet.append(("Date", "Barclays"))
    note = ("Source note", "Imported from prior workbook")
    months: list[date] = []
    for offset in range(38):
        year, month = 2023 + offset // 12, 1 + offset % 12
        months.append(date(year, month, calendar.monthrange(year, month)[1]))
        if offset == 1:
            worksheet.append((None, None))
            worksheet.append(note)
        worksheet.append((months[-1], float(offset)))
    return worksheet, months, note


def test_merge_historical_workbook_trims_legacy_contiguous_delete_overcounts_with_blank_separator() -> (
    None
):
    """Interleaved note text made the legacy span delete drop only one month (37 remain)."""
    legacy_worksheet, _, _ = _build_38_month_historical_with_internal_blank_separator()
    _legacy_contiguous_trim_non_none_column_a(legacy_worksheet, header_row=1)
    assert len(_historical_dated_row_pairs(legacy_worksheet)) == 37


def test_merge_historical_workbook_trims_legacy_contiguous_delete_undercounts_with_footer() -> None:
    """Footer text in column A inflated the legacy count and left only 35 dated rows."""
    legacy_worksheet, _, _ = _build_38_month_historical_with_footer_row()
    _legacy_contiguous_trim_non_none_column_a(legacy_worksheet, header_row=1)
    assert len(_historical_dated_row_pairs(legacy_worksheet)) == 35

    fixed_worksheet, months, footer = _build_38_month_historical_with_footer_row()
    footer_row = 45
    run_module._trim_historical_sheet_to_rolling_window(worksheet=fixed_worksheet, header_row=1)
    dated_pairs = _historical_dated_row_pairs(fixed_worksheet)
    assert len(dated_pairs) == 36
    assert dated_pairs[0][0] == months[2]
    assert fixed_worksheet.cell(row=footer_row, column=1).value == footer[0]


def test_merge_historical_workbook_trims_preserves_trailing_footer_row_index() -> None:
    footer_row = 45
    worksheet, _, footer = _build_38_month_historical_with_footer_row(footer_row=footer_row)

    run_module._trim_historical_sheet_to_rolling_window(worksheet=worksheet, header_row=1)

    assert worksheet.cell(row=footer_row, column=1).value == footer[0]
    assert worksheet.cell(row=footer_row, column=2).value == footer[1]
    assert len(_historical_dated_row_pairs(worksheet)) == 36


def test_merge_historical_workbook_trims_counts_string_dates_like_datetime_cells() -> None:
    from openpyxl import Workbook

    worksheet = Workbook().active
    worksheet.append(("Date", "Barclays"))

    months: list[date] = []
    for offset in range(38):
        year, month = 2023 + offset // 12, 1 + offset % 12
        months.append(date(year, month, calendar.monthrange(year, month)[1]))
        date_cell: date | str = months[-1].strftime("%m/%d/%Y") if offset in (0, 4) else months[-1]
        worksheet.append((date_cell, float(offset)))

    run_module._trim_historical_sheet_to_rolling_window(worksheet=worksheet, header_row=1)

    dated_pairs = _historical_dated_row_pairs(worksheet)
    assert len(dated_pairs) == 36
    assert run_module._coerce_historical_row_date(dated_pairs[0][0]) == months[2]
    assert run_module._coerce_historical_row_date(dated_pairs[-1][0]) == months[-1]


@pytest.mark.parametrize(
    ("with_separator", "footer_row"),
    [(True, None), (False, 45), (False, 40)],
    ids=["separator-and-note", "footer-after-gap", "adjacent-footer"],
)
def test_merge_historical_workbook_trims_only_dated_rows_on_consecutive_appends(
    tmp_path: Path, with_separator: bool, footer_row: int | None
) -> None:
    from openpyxl import Workbook, load_workbook

    workbook_path = tmp_path / "history.xlsx"
    workbook = Workbook()
    worksheet = workbook["Sheet"]
    worksheet.title = "Total"
    header = ("Date", "Barclays")
    note = ("Source note", "Imported from prior workbook")
    footer = ("End of history", "Reporting notes")
    worksheet.append(header)

    months: list[datetime] = []
    for offset in range(41):
        year, month = 2023 + offset // 12, 1 + offset % 12
        months.append(datetime(year, month, calendar.monthrange(year, month)[1]))

    expected: list[tuple[datetime | str, int]] = []
    for offset, month_end in enumerate(months[:38]):
        if with_separator and offset == 1:
            worksheet.append((None, None))
            worksheet.append(note)
        date_value = month_end.strftime("%m/%d/%Y") if offset in (0, 4) else month_end
        expected.append((date_value, offset))
        worksheet.append(expected[-1])
    if footer_row is not None:
        worksheet.cell(row=footer_row, column=1, value=footer[0])
        worksheet.cell(row=footer_row, column=2, value=footer[1])
    workbook.save(workbook_path)
    workbook.close()

    for offset, month_end in enumerate(months[38:], start=38):
        run_module._merge_historical_workbook(
            workbook_path=workbook_path,
            variant="all_programs",
            as_of_date=month_end.date(),
            cprs_ch_records=[{"Notional": offset, "Counterparty": "Barclays"}],
            warnings=[],
        )
        expected.append((month_end, offset))

        merged = load_workbook(workbook_path)
        try:
            total_sheet = merged["Total"]
            rows = list(total_sheet.values)
            assert len(_historical_dated_row_pairs(total_sheet)) == 36
        finally:
            merged.close()

        assert rows[0] == header
        assert [row for row in rows[1:] if row not in {(None, None), note, footer}] == expected[
            -36:
        ]
        if with_separator:
            assert rows[1:3] == [(None, None), note]
        if footer_row is not None:
            assert rows[footer_row - 1 : footer_row] == [footer]


def test_merge_historical_workbook_fails_fast_when_required_headers_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    broken = _FakeWorksheet("Total")
    broken.set_value(1, 1, "Date")
    broken.set_value(1, 2, "")
    broken.set_value(1, 3, "")
    broken.set_value(2, 1, "2025-12-31")

    workbook = _FakeWorkbook({"Total": broken})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    with pytest.raises(RuntimeError, match="Failed to update historical workbook") as exc_info:
        run_module._merge_historical_workbook(
            workbook_path=workbook_path,
            variant="all_programs",
            as_of_date=date(2026, 2, 13),
            cprs_ch_records=[{"Notional": 10.0, "Counterparty": "A"}],
            warnings=[],
        )

    message = str(exc_info.value.__cause__)
    assert "missing required columns" in message
    assert "Total" in message
    assert "at least one series column" in message
    assert broken.cell(row=3, column=1).value is None


def test_merge_historical_workbook_applies_currency_formatting_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    target = _FakeWorksheet("Total")
    target.set_value(1, 1, "Date")
    target.set_value(1, 2, "Series A")
    target.set_value(1, 3, "Series B")
    target.set_value(2, 1, "2026-01-31")

    workbook = _FakeWorkbook({"Total": target})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    run_module._merge_historical_workbook(
        workbook_path=workbook_path,
        variant="all_programs",
        as_of_date=date(2026, 2, 13),
        cprs_ch_records=[{"Notional": 10.0, "Counterparty": "Series A"}],
        formatting_profile="currency",
        warnings=[],
    )

    assert target.cell(row=3, column=2).number_format == "$#,##0.00;[Red]-$#,##0.00"
    assert target.cell(row=3, column=3).number_format == "$#,##0.00;[Red]-$#,##0.00"


def test_merge_historical_workbook_applies_accounting_formatting_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workbook_path = tmp_path / "hist.xlsx"
    workbook_path.write_bytes(b"fixture")

    target = _FakeWorksheet("Total")
    target.set_value(1, 1, "Date")
    target.set_value(1, 2, "Series A")
    target.set_value(1, 3, "Series B")
    target.set_value(2, 1, "2026-01-31")

    workbook = _FakeWorkbook({"Total": target})
    monkeypatch.setitem(
        sys.modules, "openpyxl", types.SimpleNamespace(load_workbook=lambda filename: workbook)
    )

    run_module._merge_historical_workbook(
        workbook_path=workbook_path,
        variant="all_programs",
        as_of_date=date(2026, 2, 13),
        cprs_ch_records=[{"Notional": 10.0, "Counterparty": "Series A"}],
        formatting_profile="accounting",
        warnings=[],
    )

    notional_format = target.cell(row=3, column=2).number_format
    assert isinstance(notional_format, str)
    assert "#,##0.00" in notional_format
    second_column_format = target.cell(row=3, column=3).number_format
    assert isinstance(second_column_format, str)
    assert "#,##0.00" in second_column_format


# ---------------------------------------------------------------------------
# Static distribution fallback tests
# ---------------------------------------------------------------------------


def _make_minimal_config(tmp_path: Path, *, distribution_static: bool = False) -> WorkflowConfig:
    """Return a minimal WorkflowConfig with placeholder files."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    for name in (
        "all.xlsx",
        "ex.xlsx",
        "trend.xlsx",
        "hist_all.xlsx",
        "hist_ex.xlsx",
        "hist_llc.xlsx",
        "monthly.pptx",
    ):
        (tmp_path / name).write_bytes(b"placeholder")
    return WorkflowConfig(
        as_of_date=date(2025, 12, 31),
        mosers_all_programs_xlsx=tmp_path / "all.xlsx",
        mosers_ex_trend_xlsx=tmp_path / "ex.xlsx",
        mosers_trend_xlsx=tmp_path / "trend.xlsx",
        hist_all_programs_3yr_xlsx=tmp_path / "hist_all.xlsx",
        hist_ex_llc_3yr_xlsx=tmp_path / "hist_ex.xlsx",
        hist_llc_3yr_xlsx=tmp_path / "hist_llc.xlsx",
        monthly_pptx=tmp_path / "monthly.pptx",
        distribution_static=distribution_static,
        output_root=tmp_path / "runs",
    )


def test_create_static_distribution_is_noop_when_flag_is_false(
    tmp_path: Path,
) -> None:
    """When distribution_static=False the function returns no paths and no warnings."""
    source_pptx = tmp_path / "deck.pptx"
    source_pptx.write_bytes(b"fake-pptx")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    config = _make_minimal_config(tmp_path / "cfg", distribution_static=False)
    warnings: list[str] = []

    output = run_module._create_static_distribution(
        source_pptx=source_pptx,
        run_dir=run_dir,
        config=config,
        warnings=warnings,
    )

    assert output == []
    assert warnings == []


def test_create_static_distribution_warns_on_non_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On non-Windows platforms a clear warning is emitted and no paths are returned."""
    monkeypatch.setattr("counter_risk.pipeline.run.platform.system", lambda: "Linux")

    source_pptx = tmp_path / "deck.pptx"
    source_pptx.write_bytes(b"fake-pptx")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    config = _make_minimal_config(tmp_path / "cfg", distribution_static=True)
    warnings: list[str] = []

    output = run_module._create_static_distribution(
        source_pptx=source_pptx,
        run_dir=run_dir,
        config=config,
        warnings=warnings,
    )

    assert output == []
    assert len(warnings) == 1
    assert "distribution_static" in warnings[0]
    assert "Windows" in warnings[0]


def test_create_static_distribution_warns_when_win32com_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When win32com is absent on a simulated Windows host a warning is emitted."""
    monkeypatch.setattr("counter_risk.pipeline.run.platform.system", lambda: "Windows")
    # Ensure win32com.client cannot be imported.
    monkeypatch.setitem(sys.modules, "win32com", None)
    monkeypatch.setitem(sys.modules, "win32com.client", None)

    source_pptx = tmp_path / "deck.pptx"
    source_pptx.write_bytes(b"fake-pptx")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    config = _make_minimal_config(tmp_path / "cfg", distribution_static=True)
    warnings: list[str] = []

    output = run_module._create_static_distribution(
        source_pptx=source_pptx,
        run_dir=run_dir,
        config=config,
        warnings=warnings,
    )

    assert output == []
    assert len(warnings) == 1
    assert "distribution_static" in warnings[0]
    assert "win32com" in warnings[0]


def test_create_static_distribution_rebuilds_from_slide_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows with COM, static output is rebuilt from one exported image per slide."""
    from pptx import Presentation

    monkeypatch.setattr(platform, "system", lambda: "Windows")

    source_pptx = tmp_path / "source.pptx"
    source_prs = Presentation()
    blank_layout = source_prs.slide_layouts[6]
    source_prs.slides.add_slide(blank_layout)
    source_prs.slides.add_slide(blank_layout)
    source_prs.save(str(source_pptx))

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    config = _make_minimal_config(tmp_path / "cfg", distribution_static=True)
    warnings: list[str] = []

    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        b"\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    fake_client = types.SimpleNamespace(DispatchEx=lambda *_args, **_kwargs: object())
    fake_win32com = types.ModuleType("win32com")
    cast(Any, fake_win32com).client = fake_client
    monkeypatch.setitem(sys.modules, "win32com", fake_win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)
    monkeypatch.setattr(
        run_module,
        "export_ppt_slides_as_png_via_com",
        lambda *, source_pptx, slide_images_dir: [
            slide_images_dir / "slide_0001.png",
            slide_images_dir / "slide_0002.png",
        ],
    )
    (run_dir / "_distribution_slides").mkdir(parents=True, exist_ok=True)
    (run_dir / "_distribution_slides" / "slide_0001.png").write_bytes(png_bytes)
    (run_dir / "_distribution_slides" / "slide_0002.png").write_bytes(png_bytes)

    output = run_module._create_static_distribution(
        source_pptx=source_pptx,
        run_dir=run_dir,
        config=config,
        warnings=warnings,
    )

    static_paths = [path for path in output if path.suffix == ".pptx"]
    assert len(static_paths) == 1
    assert warnings == []

    output_prs = Presentation(str(static_paths[0]))
    assert len(output_prs.slides) == 2


def test_create_static_distribution_can_overwrite_canonical_distribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pptx import Presentation

    monkeypatch.setattr(platform, "system", lambda: "Windows")

    source_pptx = tmp_path / "source.pptx"
    source_prs = Presentation()
    blank_layout = source_prs.slide_layouts[6]
    source_prs.slides.add_slide(blank_layout)
    source_prs.save(str(source_pptx))

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    output_path = run_dir / "Monthly Counterparty Exposure Report - 2025-12-31.pptx"
    output_path.write_bytes(b"old-distribution")
    config = _make_minimal_config(tmp_path / "cfg", distribution_static=True)
    warnings: list[str] = []

    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        b"\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    fake_client = types.SimpleNamespace(DispatchEx=lambda *_args, **_kwargs: object())
    fake_win32com = types.ModuleType("win32com")
    cast(Any, fake_win32com).client = fake_client
    monkeypatch.setitem(sys.modules, "win32com", fake_win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)
    monkeypatch.setattr(
        run_module,
        "export_ppt_slides_as_png_via_com",
        lambda *, source_pptx, slide_images_dir: [slide_images_dir / "slide_0001.png"],
    )
    (run_dir / "_distribution_slides").mkdir(parents=True, exist_ok=True)
    (run_dir / "_distribution_slides" / "slide_0001.png").write_bytes(png_bytes)

    output = run_module._create_static_distribution(
        source_pptx=source_pptx,
        run_dir=run_dir,
        config=config,
        warnings=warnings,
        output_path=output_path,
    )

    assert output == [output_path]
    assert warnings == []
    assert not (run_dir / f"{source_pptx.stem}_distribution_static.pptx").exists()
    assert len(Presentation(str(output_path)).slides) == 1


def test_run_pipeline_manifest_includes_distribution_static_warning(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full pipeline: distribution_static=True on non-Windows emits manifest warning."""
    fixtures = Path("tests/fixtures")
    output_root = tmp_path / "runs"

    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {output_root}",
                "distribution_static: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Force non-Windows so the fallback path is exercised.
    monkeypatch.setattr("counter_risk.pipeline.run.platform.system", lambda: "Linux")

    run_dir = run_pipeline(config_path)

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))

    # Regular PPT is still produced (distribution filename for as_of_date 2025-12-31).
    assert (run_dir / "Monthly Counterparty Exposure Report - 2025-12-31.pptx").exists()

    # Warning about static distribution being unavailable is present.
    assert any("distribution_static" in w for w in manifest["warnings"])

    # No static distribution files produced (no COM available).
    assert not (
        run_dir
        / "Monthly Counterparty Exposure Report (Master) - 2025-12-31_distribution_static.pptx"
    ).exists()
    assert not (
        run_dir / "Monthly Counterparty Exposure Report (Master) - 2025-12-31_distribution.pdf"
    ).exists()

    # Config snapshot captures the flag.
    assert manifest["config_snapshot"]["distribution_static"] is True


def test_run_pipeline_manifest_includes_pdf_skip_warning_when_com_unavailable(
    tmp_path: Path, fake_pandas: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full pipeline: export_pdf=True on non-Windows emits manifest warning and still succeeds."""
    fixtures = Path("tests/fixtures")
    output_root = tmp_path / "runs"

    config_path = tmp_path / "config.yml"
    config_path.write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                f"mosers_all_programs_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx'}",
                f"mosers_ex_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx'}",
                f"mosers_trend_xlsx: {fixtures / 'MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx'}",
                f"hist_all_programs_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx'}",
                f"hist_ex_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx'}",
                f"hist_llc_3yr_xlsx: {fixtures / 'Historical Counterparty Risk Graphs - LLC 3 Year.xlsx'}",
                f"monthly_pptx: {fixtures / 'Monthly Counterparty Exposure Report.pptx'}",
                f"output_root: {output_root}",
                "export_pdf: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("counter_risk.pipeline.run.platform.system", lambda: "Linux")

    run_dir = run_pipeline(config_path)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))

    assert (run_dir / "Monthly Counterparty Exposure Report (Master) - 2025-12-31.pptx").exists()
    assert (run_dir / "Monthly Counterparty Exposure Report - 2025-12-31.pptx").exists()
    assert not (run_dir / "Monthly Counterparty Exposure Report - 2025-12-31.pdf").exists()
    assert (
        "distribution_pdf requested but PowerPoint COM is unavailable; skipping PDF generation"
        in manifest["warnings"]
    )


# ---------------------------------------------------------------------------
# _export_chart_shapes_as_images tests
# ---------------------------------------------------------------------------


def test_export_chart_shapes_as_images_returns_empty_when_no_ole_shapes(
    tmp_path: Path,
) -> None:
    """When a presentation has no OLE/chart shapes the result dict is empty."""
    # Build a fake COM presentation with one slide containing a plain shape.
    slide_images_dir = tmp_path / "imgs"
    slide_images_dir.mkdir()

    class _FakeShape:
        Type = 1  # msoAutoShape – not OLE
        HasChart = False
        Id = 1
        Name = "Shape 1"

        def Export(self, path: str, fmt: int) -> None:  # noqa: N802  # pragma: no cover
            raise AssertionError("Export should not be called for non-OLE shapes")

    class _FakeSlide:
        Shapes = [_FakeShape()]

    class _FakePres:
        Slides = [_FakeSlide()]

        @property
        def Count(self) -> int:  # noqa: N802  # pragma: no cover
            return 1

    # Models real COM collection semantics: Slides(i)/Item(i) is 1-based, while
    # pywin32's bracket indexing is 0-based. Production code must use the 1-based
    # call form, so the fake has to offer both and index them differently.
    class _SlideList:
        def __init__(self) -> None:
            self._slides = [_FakeSlide()]
            self.Count = 1

        def __iter__(self) -> Any:
            return iter(self._slides)

        def __call__(self, idx: int) -> Any:
            if not 1 <= idx <= self.Count:
                raise IndexError(f"slide index out of range (1-based): {idx}")
            return self._slides[idx - 1]

        def Item(self, idx: int) -> Any:  # noqa: N802
            return self(idx)

        def __getitem__(self, idx: int) -> Any:
            if not 0 <= idx < self.Count:
                raise IndexError(f"slide index out of range (0-based): {idx}")
            return self._slides[idx]

    class _Presentation:
        def __init__(self) -> None:
            self.Slides = _SlideList()

    warnings: list[str] = []
    result = run_module._export_chart_shapes_as_images(
        com_presentation=_Presentation(),
        slide_images_dir=slide_images_dir,
        warnings=warnings,
    )

    assert result == {}
    assert warnings == []


def test_export_chart_shapes_as_images_records_warning_on_export_failure(
    tmp_path: Path,
) -> None:
    """When Export() raises, a warning is recorded and the shape is skipped."""
    slide_images_dir = tmp_path / "imgs"
    slide_images_dir.mkdir()

    class _FailingShape:
        Type = 7  # msoEmbeddedOLEObject
        HasChart = False
        Id = 5
        Name = "Chart 5"

        def Export(self, path: str, fmt: int) -> None:  # noqa: N802
            raise RuntimeError("COM export failed")

    class _SlideList:
        # 1-based call form (real COM) plus 0-based brackets (pywin32).
        def __init__(self) -> None:
            self.Count = 1

        def _slide(self):  # type: ignore[no-untyped-def]
            class _Slide:
                Shapes = [_FailingShape()]

            return _Slide()

        def __call__(self, idx: int):  # type: ignore[no-untyped-def]
            if not 1 <= idx <= self.Count:
                raise IndexError(f"slide index out of range (1-based): {idx}")
            return self._slide()

        def Item(self, idx: int):  # type: ignore[no-untyped-def]  # noqa: N802
            return self(idx)

        def __getitem__(self, idx: int):  # type: ignore[no-untyped-def]
            if not 0 <= idx < self.Count:
                raise IndexError(f"slide index out of range (0-based): {idx}")
            return self._slide()

    class _Presentation:
        def __init__(self) -> None:
            self.Slides = _SlideList()

    warnings: list[str] = []
    result = run_module._export_chart_shapes_as_images(
        com_presentation=_Presentation(),
        slide_images_dir=slide_images_dir,
        warnings=warnings,
    )

    assert result == {}
    assert len(warnings) == 1
    assert "Chart 5" in warnings[0]
    assert "distribution_static chart export failed" in warnings[0]


def test_export_chart_shapes_as_images_collects_ole_shapes(
    tmp_path: Path,
) -> None:
    """OLE shapes that export successfully are included in the result mapping."""
    slide_images_dir = tmp_path / "imgs"
    slide_images_dir.mkdir()
    written: list[str] = []

    class _OleShape:
        Type = 10  # msoLinkedOLEObject
        HasChart = False
        Id = 3
        Name = "Chart 3"

        def Export(self, path: str, fmt: int) -> None:  # noqa: N802
            Path(path).write_bytes(b"fake-png")
            written.append(path)

    class _SlideList:
        # 1-based call form (real COM) plus 0-based brackets (pywin32).
        def __init__(self) -> None:
            self.Count = 1

        def _slide(self):  # type: ignore[no-untyped-def]
            class _Slide:
                Shapes = [_OleShape()]

            return _Slide()

        def __call__(self, idx: int):  # type: ignore[no-untyped-def]
            if not 1 <= idx <= self.Count:
                raise IndexError(f"slide index out of range (1-based): {idx}")
            return self._slide()

        def Item(self, idx: int):  # type: ignore[no-untyped-def]  # noqa: N802
            return self(idx)

        def __getitem__(self, idx: int):  # type: ignore[no-untyped-def]
            if not 0 <= idx < self.Count:
                raise IndexError(f"slide index out of range (0-based): {idx}")
            return self._slide()

    class _Presentation:
        def __init__(self) -> None:
            self.Slides = _SlideList()

    warnings: list[str] = []
    result = run_module._export_chart_shapes_as_images(
        com_presentation=_Presentation(),
        slide_images_dir=slide_images_dir,
        warnings=warnings,
    )

    assert (1, "Chart 3") in result
    assert result[(1, "Chart 3")].exists()
    assert warnings == []


# ---------------------------------------------------------------------------
# _rebuild_pptx_replacing_charts tests
# ---------------------------------------------------------------------------


def _make_test_pptx_with_picture(tmp_path: Path, shape_name: str) -> Path:
    """Create a minimal PPTX containing one slide with a single picture shape."""
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    # Use blank slide layout.
    blank_layout = prs.slide_layouts[6]
    slide = prs.slides.add_slide(blank_layout)

    # Create a tiny 1x1 PNG (minimal valid PNG bytes).
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"  # PNG signature
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde"  # 1x1 RGB
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    img_path = tmp_path / "placeholder.png"
    img_path.write_bytes(png_bytes)

    pic = slide.shapes.add_picture(str(img_path), Inches(1), Inches(1), Inches(4), Inches(3))
    pic.name = shape_name

    out = tmp_path / "source.pptx"
    prs.save(str(out))
    return out


def test_rebuild_pptx_replacing_charts_empty_mapping_preserves_slide(
    tmp_path: Path,
) -> None:
    """With an empty chart_images mapping the output PPTX has the same slide count."""
    from pptx import Presentation

    source = _make_test_pptx_with_picture(tmp_path, "SomeShape")
    output = tmp_path / "out.pptx"

    run_module._rebuild_pptx_replacing_charts(
        source_pptx=source,
        output_path=output,
        chart_images={},
    )

    assert output.exists()
    prs = Presentation(str(output))
    assert len(prs.slides) == 1
    # Shape count unchanged when no replacements requested.
    assert len(list(prs.slides[0].shapes)) == 1


def test_rebuild_pptx_replacing_charts_replaces_named_shape(
    tmp_path: Path,
) -> None:
    """A shape matching a chart_images key is removed and replaced with a picture."""
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    shape_name = "Chart OLE 1"
    source = _make_test_pptx_with_picture(tmp_path, shape_name)

    # Replacement image (minimal valid PNG).
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    replacement = tmp_path / "replacement.png"
    replacement.write_bytes(png_bytes)

    output = tmp_path / "out.pptx"
    run_module._rebuild_pptx_replacing_charts(
        source_pptx=source,
        output_path=output,
        chart_images={(1, shape_name): replacement},
    )

    assert output.exists()
    prs = Presentation(str(output))
    slide = prs.slides[0]
    # The slide should still have exactly one shape (the replacement picture).
    shapes = list(slide.shapes)
    assert len(shapes) == 1
    assert shapes[0].shape_type == MSO_SHAPE_TYPE.PICTURE


def test_rebuild_pptx_replacing_charts_preserves_position(
    tmp_path: Path,
) -> None:
    """The replacement picture is placed at the same geometry as the original shape."""
    from pptx import Presentation

    shape_name = "OLE Chart"
    source = _make_test_pptx_with_picture(tmp_path, shape_name)

    # Record original shape geometry.
    original_prs = Presentation(str(source))
    orig_shape = list(original_prs.slides[0].shapes)[0]
    orig_left, orig_top = orig_shape.left, orig_shape.top
    orig_width, orig_height = orig_shape.width, orig_shape.height

    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    replacement = tmp_path / "replacement.png"
    replacement.write_bytes(png_bytes)

    output = tmp_path / "out.pptx"
    run_module._rebuild_pptx_replacing_charts(
        source_pptx=source,
        output_path=output,
        chart_images={(1, shape_name): replacement},
    )

    prs = Presentation(str(output))
    new_shape = list(prs.slides[0].shapes)[0]
    assert new_shape.left == orig_left
    assert new_shape.top == orig_top
    assert new_shape.width == orig_width
    assert new_shape.height == orig_height


def test_shape_match_confidence_high_when_name_is_unique() -> None:
    class _Shape:
        def __init__(self) -> None:
            self.name = "Chart 1"
            self.left = 10
            self.top = 10
            self.width = 100
            self.height = 100

    confidence = run_module._shape_match_confidence(
        target_name="Chart 1",
        candidate_shapes=[_Shape()],
    )

    assert confidence >= 0.95


def test_shape_match_confidence_low_when_name_is_duplicated() -> None:
    class _Shape:
        def __init__(self) -> None:
            self.name = "Chart 1"
            self.left = 10
            self.top = 10
            self.width = 100
            self.height = 100

    confidence = run_module._shape_match_confidence(
        target_name="Chart 1",
        candidate_shapes=[_Shape(), _Shape()],
    )

    assert confidence < 0.8


def test_rebuild_pptx_replacing_charts_replaces_whole_slide_on_low_confidence(
    tmp_path: Path,
) -> None:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    from pptx.util import Inches

    # Build a slide with duplicate names to force low-confidence per-shape matching.
    source = _make_test_pptx_with_picture(tmp_path, "Chart OLE")
    prs = Presentation(str(source))
    slide = prs.slides[0]
    second_shape_image = tmp_path / "shape2.png"
    second_shape_image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    duplicate = slide.shapes.add_picture(str(second_shape_image), Inches(2), Inches(2))
    duplicate.name = "Chart OLE"
    prs.save(str(source))

    replacement = tmp_path / "replacement.png"
    replacement.write_bytes(second_shape_image.read_bytes())
    slide_fallback = tmp_path / "slide_fallback.png"
    slide_fallback.write_bytes(second_shape_image.read_bytes())

    output = tmp_path / "out.pptx"
    run_module._rebuild_pptx_replacing_charts(
        source_pptx=source,
        output_path=output,
        chart_images={(1, "Chart OLE"): replacement},
        fallback_slide_images={1: slide_fallback},
    )

    rebuilt = Presentation(str(output))
    shapes = list(rebuilt.slides[0].shapes)
    assert len(shapes) == 1
    assert shapes[0].shape_type == MSO_SHAPE_TYPE.PICTURE


def test_rebuild_pptx_replacing_charts_raises_when_low_confidence_has_no_slide_fallback(
    tmp_path: Path,
) -> None:
    from pptx import Presentation
    from pptx.util import Inches

    source = _make_test_pptx_with_picture(tmp_path, "Chart OLE")
    prs = Presentation(str(source))
    slide = prs.slides[0]
    second_shape_image = tmp_path / "shape2.png"
    second_shape_image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    duplicate = slide.shapes.add_picture(str(second_shape_image), Inches(2), Inches(2))
    duplicate.name = "Chart OLE"
    prs.save(str(source))

    replacement = tmp_path / "replacement.png"
    replacement.write_bytes(second_shape_image.read_bytes())
    output = tmp_path / "out.pptx"

    with pytest.raises(RuntimeError, match="no slide-image fallback"):
        run_module._rebuild_pptx_replacing_charts(
            source_pptx=source,
            output_path=output,
            chart_images={(1, "Chart OLE"): replacement},
        )


def test_rebuild_pptx_replacing_charts_raises_for_full_deck_rebuild_on_low_confidence(
    tmp_path: Path,
) -> None:
    from pptx import Presentation
    from pptx.util import Inches

    source = _make_test_pptx_with_picture(tmp_path, "Chart OLE")
    prs = Presentation(str(source))
    slide = prs.slides[0]
    second_shape_image = tmp_path / "shape2.png"
    second_shape_image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    duplicate = slide.shapes.add_picture(str(second_shape_image), Inches(2), Inches(2))
    duplicate.name = "Chart OLE"
    prs.save(str(source))

    replacement = tmp_path / "replacement.png"
    replacement.write_bytes(second_shape_image.read_bytes())
    slide_fallback = tmp_path / "slide_fallback.png"
    slide_fallback.write_bytes(second_shape_image.read_bytes())
    output = tmp_path / "out.pptx"

    with pytest.raises(RuntimeError, match="full-deck static rebuild required"):
        run_module._rebuild_pptx_replacing_charts(
            source_pptx=source,
            output_path=output,
            chart_images={(1, "Chart OLE"): replacement},
            fallback_slide_images={1: slide_fallback},
            fallback_to_full_deck_rebuild=True,
        )

    assert not output.exists()


# ---------------------------------------------------------------------------
# _apply_chart_replacement tests
# ---------------------------------------------------------------------------


def test_apply_chart_replacement_skips_on_non_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On non-Windows, chart replacement is silently skipped."""
    monkeypatch.setattr("counter_risk.pipeline.run.platform.system", lambda: "Linux")
    result = run_module._apply_chart_replacement(
        master_pptx_path=tmp_path / "master.pptx",
        output_path=tmp_path / "out.pptx",
        run_dir=tmp_path,
        static_mode=False,
        warnings=[],
    )
    assert result is False


def test_apply_chart_replacement_skips_when_no_chart_shapes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When COM finds no chart shapes, replacement is skipped."""
    monkeypatch.setattr("counter_risk.pipeline.run.platform.system", lambda: "Windows")

    class _FakeShape:
        Type = 1
        HasChart = False
        Id = 1
        Name = "TextBox"

        def Export(self, path: str, fmt: str) -> None:  # noqa: N802
            raise AssertionError("should not be called")

    class _SlideList:
        Count = 1

        def __getitem__(self, idx: int) -> Any:
            class _Slide:
                Shapes = [_FakeShape()]

            return _Slide()

    class _FakePres:
        Slides = _SlideList()

        def Close(self) -> None:  # noqa: N802
            pass

    class _FakeApp:
        Visible = False
        Presentations = types.SimpleNamespace(Open=lambda *a, **kw: _FakePres())

        def Quit(self) -> None:  # noqa: N802
            pass

    fake_client = types.SimpleNamespace(DispatchEx=lambda *a, **kw: _FakeApp())
    fake_win32com = types.ModuleType("win32com")
    cast(Any, fake_win32com).client = fake_client
    monkeypatch.setitem(sys.modules, "win32com", fake_win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)

    source = tmp_path / "master.pptx"
    source.write_bytes(b"fake")
    warnings: list[str] = []
    result = run_module._apply_chart_replacement(
        master_pptx_path=source,
        output_path=tmp_path / "out.pptx",
        run_dir=tmp_path,
        static_mode=False,
        warnings=warnings,
    )
    assert result is False


def test_apply_chart_replacement_returns_false_on_com_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When COM session raises, replacement returns False and records a warning."""
    monkeypatch.setattr("counter_risk.pipeline.run.platform.system", lambda: "Windows")

    class _FailApp:
        Visible = False
        Presentations = types.SimpleNamespace(
            Open=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("COM init failed"))
        )

        def Quit(self) -> None:  # noqa: N802
            pass

    fake_client = types.SimpleNamespace(DispatchEx=lambda *a, **kw: _FailApp())
    fake_win32com = types.ModuleType("win32com")
    cast(Any, fake_win32com).client = fake_client
    monkeypatch.setitem(sys.modules, "win32com", fake_win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)

    source = tmp_path / "master.pptx"
    source.write_bytes(b"fake")
    warnings: list[str] = []
    result = run_module._apply_chart_replacement(
        master_pptx_path=source,
        output_path=tmp_path / "out.pptx",
        run_dir=tmp_path,
        static_mode=False,
        warnings=warnings,
    )
    assert result is False
    assert any("chart_replacement COM session failed" in w for w in warnings)


def test_apply_chart_replacement_defers_to_full_deck_static_rebuild_on_low_confidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In static mode, low-confidence matching defers to full-deck static rebuild."""
    monkeypatch.setattr("counter_risk.pipeline.run.platform.system", lambda: "Windows")

    class _FakeShape:
        Type = 7
        HasChart = False
        Id = 1
        Name = "Chart 1"

    class _Slide:
        Shapes = [_FakeShape()]

        def Export(self, path: str, fmt: str) -> None:  # noqa: N802
            Path(path).write_bytes(b"fake-slide-png")

    class _SlideList:
        Count = 1

        def __getitem__(self, idx: int) -> Any:
            return _Slide()

    class _FakePres:
        Slides = _SlideList()

        def Close(self) -> None:  # noqa: N802
            pass

    class _FakeApp:
        Visible = False
        Presentations = types.SimpleNamespace(Open=lambda *a, **kw: _FakePres())

        def Quit(self) -> None:  # noqa: N802
            pass

    fake_client = types.SimpleNamespace(DispatchEx=lambda *a, **kw: _FakeApp())
    fake_win32com = types.ModuleType("win32com")
    cast(Any, fake_win32com).client = fake_client
    monkeypatch.setitem(sys.modules, "win32com", fake_win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", fake_client)

    source = tmp_path / "master.pptx"
    source.write_bytes(b"fake")
    output = tmp_path / "out.pptx"
    chart_image = tmp_path / "chart.png"
    chart_image.write_bytes(b"fake-chart-png")

    monkeypatch.setattr(
        run_module,
        "_export_chart_shapes_as_images",
        lambda **_kwargs: {(1, "Chart 1"): chart_image},
    )

    def _raise_full_deck_rebuild(**_kwargs: Any) -> None:
        raise RuntimeError(
            "Chart replacement confidence check failed; full-deck static rebuild required "
            "for slide(s): 1"
        )

    monkeypatch.setattr(run_module, "_rebuild_pptx_replacing_charts", _raise_full_deck_rebuild)

    warnings: list[str] = []
    result = run_module._apply_chart_replacement(
        master_pptx_path=source,
        output_path=output,
        run_dir=tmp_path,
        static_mode=True,
        warnings=warnings,
    )

    assert result is False
    assert any("deferring to full-deck static rebuild" in w for w in warnings)


def _is_github_actions() -> bool:
    return os.getenv("GITHUB_ACTIONS", "").lower() == "true"


def _ci_pr_number() -> str | None:
    explicit = os.getenv("PR_NUMBER", "").strip()
    if explicit:
        return explicit
    ref = os.getenv("GITHUB_REF", "").strip()
    prefix = "refs/pull/"
    if not ref.startswith(prefix):
        return None
    number = ref[len(prefix) :].split("/", 1)[0]
    return number if number.isdigit() else None


def _set_ci_pr_number(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.getenv("PR_NUMBER", "").strip():
        return
    pr_number = _ci_pr_number()
    if pr_number is not None:
        monkeypatch.setenv("PR_NUMBER", pr_number)


def _write_ci_langsmith_fleet_artifact(
    records: list[dict[str, Any]],
    *,
    root: Path | None = None,
) -> Path | None:
    if not _is_github_actions():
        return None
    repo_root = root or Path.cwd()
    return run_module.write_fleet_records(
        repo_root / "artifacts" / "langsmith" / run_module.LANGSMITH_FLEET_ARTIFACT_NAME,
        records,
    )


def test_copy_row_presentation_carries_formats_to_appended_row() -> None:
    """Appended rows must inherit the sheet's display conventions.

    The historical workbooks show dates as mmm-yy and values in an accounting
    format. openpyxl creates new cells with the default "General" format, so
    without copying the prior row's presentation an appended row rendered as an
    ISO date with unformatted numbers -- visually inconsistent with every other
    row in a workbook the analysts maintain by hand.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font

    workbook = Workbook()
    worksheet = workbook.active
    date_format = r"[$-409]mmm\-yy;@"
    accounting_format = r'_(* #,##0_);_(* \(#,##0\);_(* "-"??_);_(@_)'

    worksheet.cell(row=5, column=1).number_format = date_format
    worksheet.cell(row=5, column=2).number_format = accounting_format
    worksheet.cell(row=5, column=2).font = Font(name="Calibri", size=11, bold=True)

    run_module._copy_row_presentation(worksheet=worksheet, source_row=5, target_row=6, max_column=2)

    assert worksheet.cell(row=6, column=1).number_format == date_format
    assert worksheet.cell(row=6, column=2).number_format == accounting_format
    assert worksheet.cell(row=6, column=2).font.bold is True
    # Presentation only -- values must not be carried down.
    assert worksheet.cell(row=6, column=1).value is None
    assert worksheet.cell(row=6, column=2).value is None


@pytest.mark.parametrize("shape", ["single", "split", "reversed", "aliases"])
def test_write_change_attribution_split_current_conservation(tmp_path: Path, shape: str) -> None:
    rows = [{"counterparty": "Desk A", "Notional": 300.0, "NotionalChange": 50.0}]
    if shape != "single":
        rows = [
            {"counterparty": "Desk A", "Notional": 100.0, "NotionalChange": 25.0},
            {
                "counterparty": "Desk-A" if shape == "aliases" else "Desk A",
                "Notional": 200.0,
                "NotionalChange": 25.0,
            },
        ]
        if shape == "reversed":
            rows.reverse()
    warnings: list[str] = []
    paths = run_module._write_change_attribution_outputs(
        run_dir=tmp_path,
        parsed_by_variant={"all_programs": {"totals": _FakeDataFrame(records=rows)}},
        warnings=warnings,
    )
    assert warnings == []
    assert paths == [tmp_path / "change_attribution.csv", tmp_path / "change_attribution.md"]
    with paths[0].open(newline="", encoding="utf-8") as handle:
        report_rows = list(csv.DictReader(handle))
    assert sum(float(row["current_notional"]) for row in report_rows) == 300.0
    assert sum(float(row["prior_notional"]) for row in report_rows) == 250.0
    assert sum(float(row["notional_change"]) for row in report_rows) == 50.0
    assert all(row["confidence"] == "High" for row in report_rows)


@pytest.mark.slow
@pytest.mark.parametrize(
    "cash_amount,cash_override,explicit",
    [
        pytest.param(1234567.0, None, False, id="source-cash"),
        pytest.param(7654321.0, None, True, id="explicit-image"),
        pytest.param(1234567.0, 0.0, False, id="zero-override"),
        pytest.param(1234567.0, -1234567.0, True, id="negative-override-explicit-image"),
    ],
)
def test_screenshot_repo_cash_agrees_with_historical_and_totals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cprs_workflow_config: WorkflowConfig,
    cash_amount: float,
    cash_override: float | None,
    explicit: bool,
) -> None:
    """Exercise source cash and overrides through parse/history/export/PPT."""
    import yaml
    from openpyxl import load_workbook
    from PIL import Image

    from counter_risk.integrations import excel_com

    config = cprs_workflow_config
    assert config.cash_source_path is not None
    config.cash_source_path.write_text(f"counterparty,cash_value\nCIBC,{cash_amount}\n")
    expected_cash = cash_amount if cash_override is None else cash_override
    if cash_override is not None:
        overrides = tmp_path / "cash-overrides.csv"
        overrides.write_text(f"counterparty,cash_value\nCIBC,{cash_override}\n")
        config = config.model_copy(update={"cash_overrides_csv": overrides})
    original_hashes = {path: _sha256(path) for path in (tmp_path / "inputs").iterdir()}
    explicit_image = tmp_path / "explicit.png"
    Image.new("RGB", (20, 20), "red").save(explicit_image)
    if explicit:
        config = config.model_copy(update={"screenshot_inputs": {"slide1": explicit_image}})
    seen: list[Path] = []

    def export(*, workbook_path: Path, sheet_name: str, output_png: Path) -> Path:
        seen.append(workbook_path)
        if workbook_path == config.mosers_all_programs_xlsx or workbook_path.name.startswith(
            "all_programs_"
        ):
            workbook = load_workbook(workbook_path, data_only=True)
            try:
                cash = [row[3] for row in workbook[sheet_name].values if row[2] == "CIBC"]
                assert cash == [expected_cash], "exporter input disagrees with authoritative cash"
            finally:
                workbook.close()
        assert workbook_path.resolve().is_relative_to((tmp_path / "run").resolve())
        output_png.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (20, 20), "blue").save(output_png)
        return output_png

    monkeypatch.setattr(excel_com, "export_worksheet_range_as_png", export)
    monkeypatch.setattr(
        run_module,
        "_refresh_ppt_links",
        lambda _: run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SUCCESS),
    )
    original_compute = run_module._compute_metrics
    totals_cash: list[float] = []

    def compute(parsed: dict[str, dict[str, Any]]) -> Any:
        totals_cash.extend(
            float(row["Cash"])
            for row in run_module._records(parsed["all_programs"]["totals"])
            if row["counterparty"] == "CIBC"
        )
        return original_compute(parsed)

    monkeypatch.setattr(run_module, "_compute_metrics", compute)
    config_path = tmp_path / "cash-reporting.yml"
    config_path.write_text(yaml.safe_dump(config.model_dump(mode="json")))
    run_dir = run_pipeline(config_path, output_dir=tmp_path / "run")
    assert len(seen) == 6
    assert totals_cash == [expected_cash]
    historical = load_workbook(run_dir / config.hist_all_programs_3yr_xlsx.name, data_only=True)
    try:
        rows = list(historical["Cash"].values)
        header = next(row for row in rows if "CIBC" in row)
        cash_column = header.index("CIBC")
        dated_rows = [
            row for row in rows if hasattr(row[0], "date") and row[0].date() == config.as_of_date
        ]
        assert dated_rows[-1][cash_column] == expected_cash
    finally:
        historical.close()
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    master = next(run_dir.glob("* (Master) - *.pptx"))
    pictures = [
        shape
        for shape in Presentation(master).slides[0].shapes
        if shape.shape_type == MSO_SHAPE_TYPE.PICTURE
    ]
    if explicit:
        assert pictures[0].image.blob == explicit_image.read_bytes()
    else:
        assert pictures[0].image.blob == (run_dir / "_screenshots/all_programs_ch.png").read_bytes()
    assert {path: _sha256(path) for path in original_hashes} == original_hashes


def _write_scope_workflow_config(tmp_path: Path) -> Path:
    """Write tiny real XLSX/PPTX inputs under tmp_path for Gate-speed pipeline tests.

    Shared by provenance hashing and limit-scope gates so those checks never open
    the style-heavy archived MOSERS/Historical/Monthly fixtures.
    """

    import yaml
    from openpyxl import Workbook
    from pptx import Presentation

    config = _minimal_workflow_config(tmp_path)
    for field in (
        "mosers_all_programs_xlsx",
        "mosers_ex_trend_xlsx",
        "mosers_trend_xlsx",
        "hist_all_programs_3yr_xlsx",
        "hist_ex_llc_3yr_xlsx",
        "hist_llc_3yr_xlsx",
    ):
        workbook = Workbook()
        workbook.save(getattr(config, field))
        workbook.close()
    Presentation().save(config.monthly_pptx)
    config_path = tmp_path / "config.yml"
    config_path.write_text(yaml.safe_dump(config.model_dump(mode="json")), encoding="utf-8")
    return config_path


@pytest.mark.parametrize("authoritative", [200_000_000.0, 300_000_000.0])
@pytest.mark.parametrize("entrypoint", ["pipeline", "cli"])
def test_all_programs_limit_scope_propagates_to_pipeline_and_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    authoritative: float,
    entrypoint: str,
) -> None:
    """Use real pandas, limit evaluation, CSV, manifest, quality and CLI handling."""
    import pandas as pd

    from counter_risk.cli import main

    config_path = _write_scope_workflow_config(tmp_path)
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir()
    limits_path.write_text(
        "schema_version: 1\nlimits:\n  - entity_type: counterparty\n"
        "    entity_name: citibank\n    limit_kind: absolute_notional\n"
        "    limit_value: 250000000\n    severity: fail\n",
        encoding="utf-8",
    )
    parsed = {}
    for variant, notional in (
        ("all_programs", authoritative),
        ("ex_trend", 150_000_000.0),
        ("trend", 0.0),
    ):
        parsed[variant] = {
            "totals": pd.DataFrame(
                [{"counterparty": "Citibank", "Notional": notional, "NotionalChange": 0.0}]
            ),
            "futures": pd.DataFrame(
                [
                    {
                        "account": "acct-1",
                        "description": "desc",
                        "class": "Treasury",
                        "fcm": "fcm-a",
                        "clearing_house": "ch-a",
                        "notional": 50_000_000.0,
                    }
                ]
            ),
            "cprs_ch": pd.DataFrame(
                [{"Segment": "totals", "Counterparty": "Citibank", "Notional": notional}]
            ),
        }
    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: parsed)
    monkeypatch.setattr(run_module, "_update_historical_outputs", lambda **kwargs: [])
    monkeypatch.setattr(
        run_module,
        "_write_outputs",
        lambda **kwargs: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )
    breached = authoritative > 250_000_000.0
    if entrypoint == "cli":
        assert main(["run", "--config", str(config_path)]) == int(breached)
        output = capsys.readouterr().out
        assert ("Fail-severity limit breach" in output) == breached
        assert ("run completed:" in output) == (not breached)
    elif breached:
        with pytest.raises(RuntimeError, match="Fail-severity limit breach"):
            run_pipeline(config_path)
    else:
        assert run_pipeline(config_path) == tmp_path / "runs" / "2025-12-31"

    run_dir = tmp_path / "runs" / "2025-12-31"
    manifest = json.loads((run_dir / "manifest.json").read_text())
    summary = manifest["limit_breach_summary"]
    assert summary["has_breaches"] is breached
    assert summary["breach_count"] == summary["fail_breach_count"] == int(breached)
    assert summary["warning_breach_count"] == 0
    assert summary["max_severity"] == ("fail" if breached else None)
    csv_path = run_dir / "limit_breaches.csv"
    assert csv_path.exists() is breached
    assert ("limit_breaches.csv" in manifest["output_paths"]) is breached
    findings = [
        finding
        for finding in manifest["data_quality"]["findings"]
        if finding["category"] == "limits"
    ]
    if breached:
        with csv_path.open(newline="", encoding="utf-8") as source:
            rows = list(csv.DictReader(source))
        assert len(rows) == 1
        assert rows[0]["severity"] == "fail"
        assert float(rows[0]["actual_value"]) == 300_000_000.0
        assert float(rows[0]["breach_amount"]) == 50_000_000.0
        assert any(finding["severity"] == "fail" for finding in findings)
        assert manifest["data_quality"]["overall_status"] == "fail"
    else:
        assert findings == []
        assert manifest["data_quality"]["overall_status"] != "fail"
    quality = (run_dir / "DATA_QUALITY_SUMMARY.txt").read_text()
    assert ("Overall status: FAIL (RED)" in quality) is breached
    assert ("Do not send" in quality) is breached


@pytest.mark.parametrize("strict", [False, True])
def test_all_programs_missing_entity_stage_ignores_subset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    strict: bool,
) -> None:
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir()
    limits_path.write_text(
        f"schema_version: 1\nstrict_missing_entities: {str(strict).lower()}\nlimits:\n"
        "  - entity_type: counterparty\n    entity_name: citibank\n"
        "    limit_kind: absolute_notional\n    limit_value: 250000000\n",
        encoding="utf-8",
    )
    parsed = {
        "all_programs": {"totals": [], "futures": []},
        "ex_trend": {
            "totals": [{"counterparty": "Citibank", "Notional": 150_000_000.0}],
            "futures": [],
        },
    }
    warnings: list[str] = []
    if strict:
        with pytest.raises(RuntimeError, match="Configured limit entities are missing"):
            run_module._compute_and_write_limit_breaches(
                parsed_by_variant=parsed, run_dir=tmp_path, warnings=warnings
            )
    else:
        result = run_module._compute_and_write_limit_breaches(
            parsed_by_variant=parsed, run_dir=tmp_path, warnings=warnings
        )
        assert result.breach_count == 0
        assert any("counterparty:citibank" in warning for warning in warnings)
    assert not (tmp_path / "limit_breaches.csv").exists()


def test_all_programs_missing_authority_fails_limit_stage(tmp_path: Path) -> None:
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir()
    limits_path.write_text(
        "schema_version: 1\nlimits:\n  - entity_type: counterparty\n"
        "    entity_name: citibank\n    limit_kind: absolute_notional\n"
        "    limit_value: 250000000\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Missing authoritative All Programs"):
        run_module._compute_and_write_limit_breaches(
            parsed_by_variant={"ex_trend": {"totals": [], "futures": []}},
            run_dir=tmp_path,
            warnings=[],
        )
    assert not (tmp_path / "limit_breaches.csv").exists()


def test_all_programs_missing_authority_rejected_by_full_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config_path = _write_scope_workflow_config(tmp_path)
    parsed = _minimal_parsed_by_variant()
    del parsed["all_programs"]
    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: parsed)
    with pytest.raises(RuntimeError, match="Pipeline failed during parse stage") as error:
        run_pipeline(config_path)
    assert isinstance(error.value.__cause__, ValueError)
    assert "Missing parsed variants: all_programs" in str(error.value.__cause__)
    assert "Missing parsed variants: all_programs" in caplog.text
    assert not list((tmp_path / "runs").rglob("manifest.json"))
    assert not list((tmp_path / "runs").rglob("limit_breaches.csv"))


@pytest.mark.slow
@pytest.mark.parametrize(
    ("entity_type", "canonical_key", "display_name", "alias", "other_name", "other_alias"),
    [
        ("clearing_house", "cme", "CME", "CME Clearing House", "ICE", "ICE Clear U.S."),
        (
            "fcm",
            "bank_of_america",
            "Bank of America",
            "Bank of America, NA",
            "Goldman Sachs",
            "Goldman Sachs Int'l",
        ),
    ],
)
def test_limit_alias_pipeline_csv_and_manifest_are_identical_under_strict_missing(
    tmp_path: Path,
    fake_pandas: None,
    monkeypatch: pytest.MonkeyPatch,
    entity_type: str,
    canonical_key: str,
    display_name: str,
    alias: str,
    other_name: str,
    other_alias: str,
) -> None:
    fixtures = Path("tests/fixtures")
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir()
    limits_path.write_text(
        "schema_version: 1\nstrict_missing_entities: true\nlimits:\n"
        f"  - entity_type: {entity_type}\n    entity_name: {canonical_key}\n"
        "    limit_value: 0.35\n    limit_kind: percent_of_total\n",
        encoding="utf-8",
    )
    _use_limit_config_path(monkeypatch, limits_path)
    # Start from fixed parsed rows and exercise the limit CSV and manifest stages.
    monkeypatch.setattr(run_module, "_collect_cprs_header_candidates", lambda **kwargs: [])
    monkeypatch.setattr(run_module, "_run_reconciliation_checks", lambda **kwargs: {})
    monkeypatch.setattr(run_module, "_update_historical_outputs", lambda **kwargs: [])
    monkeypatch.setattr(
        run_module,
        "_write_outputs",
        lambda **kwargs: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )
    inputs = {
        "mosers_all_programs_xlsx": "MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx",
        "mosers_ex_trend_xlsx": "MOSERS Counterparty Risk Summary 12-31-2025 - Ex Trend.xlsx",
        "mosers_trend_xlsx": "MOSERS Counterparty Risk Summary 12-31-2025 - Trend.xlsx",
        "hist_all_programs_3yr_xlsx": "Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx",
        "hist_ex_llc_3yr_xlsx": "Historical Counterparty Risk Graphs - ex LLC 3 Year.xlsx",
        "hist_llc_3yr_xlsx": "Historical Counterparty Risk Graphs - LLC 3 Year.xlsx",
        "monthly_pptx": "Monthly Counterparty Exposure Report.pptx",
    }
    observed = []
    for index, entity_rows in enumerate(
        [
            [(display_name, 60.0), (other_name, 40.0)],
            [(alias, 60.0), (other_alias, 40.0)],
            [(display_name, 30.0), (alias, 30.0), (other_alias, 40.0)],
        ]
    ):
        config_path = tmp_path / f"alias-{index}.yml"
        config_path.write_text(
            "as_of_date: 2025-12-31\n"
            + "".join(f"{key}: {fixtures / name}\n" for key, name in inputs.items())
            + f"output_root: {tmp_path / str(index)}\n",
            encoding="utf-8",
        )
        parsed = {
            variant: {
                "totals": _FakeDataFrame(
                    records=[], columns=["counterparty", "Notional", "NotionalChange"]
                ),
                "futures": _FakeDataFrame(
                    records=[
                        {
                            "account": f"account-{row}",
                            "description": "fixture",
                            "class": "Rates",
                            "fcm": "fixture-fcm",
                            "clearing_house": "fixture-clearing-house",
                            entity_type: label,
                            "notional": amount,
                        }
                        for row, (label, amount) in enumerate(entity_rows)
                    ]
                ),
            }
            for variant in ("all_programs", "ex_trend", "trend")
        }
        monkeypatch.setattr(
            run_module, "_parse_inputs", lambda _, parsed=parsed: _with_cprs_ch(parsed)
        )
        run_dir = run_pipeline(config_path)
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        summary = manifest["limit_breach_summary"]
        assert summary["breach_count"] == summary["warning_breach_count"] == 1
        assert not any(
            "configured limit entities missing" in warning for warning in manifest["warnings"]
        )
        observed.append(((run_dir / "limit_breaches.csv").read_bytes(), summary))
    assert observed[0] == observed[1] == observed[2]


@pytest.mark.parametrize("strict_missing_entities", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_unknown_clearing_house_limit_warns_or_raises_and_disabled_limits_are_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    strict_missing_entities: bool,
    enabled: bool,
) -> None:
    limits_path = tmp_path / "config" / "limits.yml"
    limits_path.parent.mkdir()
    limits_path.write_text(
        "schema_version: 1\n"
        f"strict_missing_entities: {str(strict_missing_entities).lower()}\n"
        "limits:\n"
        "  - entity_type: clearing_house\n    entity_name: cme\n"
        "    limit_value: 0.35\n    limit_kind: percent_of_total\n"
        f"    enabled: {str(enabled).lower()}\n"
        "  - entity_type: clearing_house\n    entity_name: ice\n"
        "    limit_value: 1\n    limit_kind: absolute_notional\n    enabled: false\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(run_module, "_resolve_repo_root", lambda: tmp_path)
    parsed = {
        "all_programs": {
            "totals": [],
            "futures": [
                {"clearing_house": "Unregistered Clearing House", "notional": 60.0},
                {"clearing_house": "ICE Clear U.S.", "notional": 40.0},
            ],
        }
    }
    warnings: list[str] = []
    if enabled and strict_missing_entities:
        with pytest.raises(RuntimeError, match="strict_missing_entities.*clearing_house:cme"):
            run_module._compute_and_write_limit_breaches(
                parsed_by_variant=parsed, run_dir=tmp_path, warnings=warnings
            )
        assert warnings == []
    else:
        result = run_module._compute_and_write_limit_breaches(
            parsed_by_variant=parsed, run_dir=tmp_path, warnings=warnings
        )
        assert result.breach_count == 0
        assert result.csv_path is None
        if enabled:
            assert warnings == [
                "Limit check warning: configured limit entities missing from exposure data; "
                "clearing_house:cme"
            ]
            assert warnings[0] in caplog.text
        else:
            assert warnings == []
    assert not (tmp_path / "limit_breaches.csv").exists()


def _write_balanced_historical_workbook(
    path: Path, *, sheets: dict[str, tuple[str, ...]], prior_values: dict[str, dict[str, float]]
) -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    default_sheet = workbook.active
    assert default_sheet is not None
    workbook.remove(default_sheet)
    prior_date = date(2025, 11, 30)
    for sheet_name, headers in sheets.items():
        sheet = workbook.create_sheet(title=sheet_name)
        sheet.cell(row=1, column=1, value="Date")
        sheet.cell(row=2, column=1, value=prior_date)
        values = prior_values.get(sheet_name, {})
        for col_index, header in enumerate(headers, start=2):
            sheet.cell(row=1, column=col_index, value=header)
            sheet.cell(row=2, column=col_index, value=values.get(header, 0.0))
    workbook.save(path)
    workbook.close()


def _build_strict_repo_cash_pipeline_inputs(
    tmp_path: Path,
    *,
    fail_policy: Literal["warn", "strict"],
    daily_holdings_pdf: Path,
    cibc_notional_shortfall: float = 0.0,
    cash_overrides_csv: Path | None = None,
) -> tuple[Path, dict[str, dict[str, Any]]]:
    import pandas as pd
    import yaml
    from openpyxl import Workbook
    from pptx import Presentation

    config = _minimal_workflow_config(tmp_path, fail_policy=fail_policy).model_copy(
        update={
            "daily_holdings_pdf": daily_holdings_pdf,
            "enable_ppt_output": False,
            "cash_overrides_csv": cash_overrides_csv,
        }
    )
    for mosers_field in (
        "mosers_all_programs_xlsx",
        "mosers_ex_trend_xlsx",
        "mosers_trend_xlsx",
    ):
        workbook = Workbook()
        workbook.save(getattr(config, mosers_field))
        workbook.close()

    _write_balanced_historical_workbook(
        config.hist_all_programs_3yr_xlsx,
        sheets={
            "Total": ("Citibank", "CIBC"),
            "Total x-clearing": ("Citibank", "CIBC"),
            "Cash": ("CIBC", "ASL", "South Street", "Citibank"),
            "Class": ("TIPS", "Treasury", "Equity", "Commodity", "Currency"),
            "TIPS": ("CIBC",),
            "Nominal": ("CIBC",),
            "Equity": ("Citibank", "CIBC"),
            "Currency": ("Citibank",),
            "Commodity": ("Citibank",),
        },
        prior_values={
            "Total": {"Citibank": 100_000.0, "CIBC": 60_000.0},
            "Total x-clearing": {"Citibank": 100_000.0, "CIBC": 60_000.0},
            "Cash": {
                "CIBC": 1_000_000.0,
                "ASL": 250_000.0,
                "South Street": 100_000.0,
                "Citibank": 35_000.0,
            },
            "Class": {
                "TIPS": 0.1,
                "Treasury": 0.2,
                "Equity": 0.7,
                "Commodity": 0.0,
                "Currency": 0.0,
            },
            "TIPS": {"CIBC": 10_000.0},
            "Nominal": {"CIBC": 20_000.0},
            "Equity": {"Citibank": 100_000.0, "CIBC": 30_000.0},
            "Currency": {"Citibank": 0.0},
            "Commodity": {"Citibank": 0.0},
        },
    )
    _write_balanced_historical_workbook(
        config.hist_ex_llc_3yr_xlsx,
        sheets={
            "Total": ("Citibank",),
            "Class": ("TIPS", "Treasury", "Equity", "Commodity", "Currency"),
        },
        prior_values={
            "Total": {"Citibank": 50_000.0},
            "Class": {"Equity": 1.0},
        },
    )
    _write_balanced_historical_workbook(
        config.hist_llc_3yr_xlsx,
        sheets={
            "Total": ("CME",),
            "Class": ("TIPS", "Treasury", "Equity", "Commodity", "Currency"),
        },
        prior_values={
            "Total": {"CME": 25_000.0},
            "Class": {"Equity": 1.0},
        },
    )
    Presentation().save(config.monthly_pptx)

    config_path = tmp_path / f"config-{fail_policy}.yml"
    config_path.write_text(yaml.safe_dump(config.model_dump(mode="json")), encoding="utf-8")

    cibc_pre_notional = 60_000.0 - cibc_notional_shortfall
    all_programs_totals = pd.DataFrame(
        [
            {
                "counterparty": "Citibank",
                "TIPS": 0.0,
                "Treasury": 0.0,
                "Equity": 100_000.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 100_000.0,
                "NotionalChange": 5_000.0,
            },
            {
                "counterparty": "CIBC",
                "TIPS": 10_000.0,
                "Treasury": 20_000.0,
                "Equity": 30_000.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": cibc_pre_notional,
                "NotionalChange": 2_000.0,
            },
        ]
    )
    all_programs_cprs_ch = pd.DataFrame(
        [
            {
                "Segment": "totals",
                "Counterparty": "Citigroup",
                "Cash": 0.0,
                "TIPS": 0.0,
                "Treasury": 0.0,
                "Equity": 100_000.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 100_000.0,
                "NotionalChangeFromPriorMonth": 5_000.0,
            },
            {
                "Segment": "totals",
                "Counterparty": "CIBC",
                "Cash": 0.0,
                "TIPS": 10_000.0,
                "Treasury": 20_000.0,
                "Equity": 30_000.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 60_000.0,
                "NotionalChangeFromPriorMonth": 2_000.0,
            },
            {
                "Segment": "repo",
                "Counterparty": "Citigroup",
                "Cash": 35_000.0,
                "TIPS": 0.0,
                "Treasury": 0.0,
                "Equity": 0.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 35_000.0,
                "NotionalChangeFromPriorMonth": 0.0,
            },
        ]
    )
    ex_trend_totals = pd.DataFrame(
        [
            {
                "counterparty": "Citibank",
                "TIPS": 0.0,
                "Treasury": 0.0,
                "Equity": 50_000.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 50_000.0,
                "NotionalChange": 0.0,
            }
        ]
    )
    ex_trend_cprs_ch = pd.DataFrame(
        [
            {
                "Segment": "totals",
                "Counterparty": "Citibank",
                "Cash": 0.0,
                "TIPS": 0.0,
                "Treasury": 0.0,
                "Equity": 50_000.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 50_000.0,
                "NotionalChangeFromPriorMonth": 0.0,
            }
        ]
    )
    empty_futures = pd.DataFrame(
        columns=["account", "description", "class", "fcm", "clearing_house", "notional"]
    )
    trend_futures = pd.DataFrame(
        [
            {
                "account": "acct-1",
                "description": "E-Mini",
                "class": "Equity",
                "fcm": "FCM A",
                "clearing_house": "CME",
                "notional": 25_000.0,
            }
        ]
    )
    trend_cprs_ch = pd.DataFrame(
        [
            {
                "Segment": "futures",
                "Counterparty": "CME",
                "Cash": 0.0,
                "TIPS": 0.0,
                "Treasury": 0.0,
                "Equity": 25_000.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 25_000.0,
                "NotionalChangeFromPriorMonth": 0.0,
            }
        ]
    )
    parsed_by_variant: dict[str, dict[str, Any]] = {
        "all_programs": {
            "totals": all_programs_totals,
            "futures": empty_futures.copy(),
            "cprs_ch": all_programs_cprs_ch,
        },
        "ex_trend": {
            "totals": ex_trend_totals,
            "futures": empty_futures.copy(),
            "cprs_ch": ex_trend_cprs_ch,
        },
        "trend": {
            "totals": pd.DataFrame(columns=["counterparty", "Notional", "NotionalChange"]),
            "futures": trend_futures,
            "cprs_ch": trend_cprs_ch,
        },
    }
    return config_path, parsed_by_variant


def test_weekly_review_reconcile_all_programs_totals_on_a_consistent_basis_after_repo_cash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Balanced All Programs + Repo Cash fixture passes strict reconciliation; shortfall still fails.

    Uses the existing ``daily_holdings_sample_1.pdf`` fixture to capture pre-overlay
    and post-overlay totals, verifies both class-breakdown sanity and CPRS-CH
    totals reconciliation compare operands on the same post-overlay basis and
    record that basis in audit output, and confirms a real shortfall still triggers
    the existing strict failure and reconciliation finding.
    """
    from counter_risk.parsers.daily_holdings_pdf import parse_daily_holdings_pdf

    holdings_fixture = Path("tests/fixtures/daily_holdings_sample_1.pdf").resolve()
    fixture_repo_cash = parse_daily_holdings_pdf(holdings_fixture)
    assert fixture_repo_cash == {
        "ASL": 300_000.0,
        "CIBC": 1_250_000.0,
        "South Street": 150_000.0,
    }
    expected_repo_cash_total = sum(fixture_repo_cash.values())
    assert expected_repo_cash_total == pytest.approx(1_700_000.0)

    # 1) Balanced strict monthly run with existing holdings Repo Cash fixture.
    balanced_root = tmp_path / "balanced-strict"
    balanced_root.mkdir()
    strict_config_path, balanced_parsed = _build_strict_repo_cash_pipeline_inputs(
        balanced_root,
        fail_policy="strict",
        daily_holdings_pdf=holdings_fixture,
    )
    pre_overlay_rows = {
        row["counterparty"]: float(row["Notional"])
        for row in run_module._records(balanced_parsed["all_programs"]["totals"])
    }
    pre_overlay_total = sum(pre_overlay_rows.values())
    assert pre_overlay_rows == {"Citibank": 100_000.0, "CIBC": 60_000.0}
    assert pre_overlay_total == pytest.approx(160_000.0)
    pre_overlay_ch = [
        row
        for row in run_module._records(balanced_parsed["all_programs"]["cprs_ch"])
        if row["Segment"] == "totals"
    ]
    assert {row["Counterparty"]: row["Notional"] for row in pre_overlay_ch} == {
        "Citigroup": 100_000.0,
        "CIBC": 60_000.0,
    }

    captured_adjusted: dict[str, Any] = {}
    original_compute_metrics = run_module._compute_metrics

    def _capture_adjusted_metrics(
        parsed_by_variant: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        rows = run_module._records(parsed_by_variant["all_programs"]["totals"])
        captured_adjusted["by_counterparty"] = {
            row["counterparty"]: {
                "Cash": run_module._row_numeric_value(row, aliases=("Cash", "cash")),
                "Notional": float(row["Notional"]),
            }
            for row in rows
        }
        captured_adjusted["total_notional"] = sum(float(row["Notional"]) for row in rows)
        return original_compute_metrics(parsed_by_variant)

    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: balanced_parsed)
    monkeypatch.setattr(run_module, "_compute_metrics", _capture_adjusted_metrics)
    monkeypatch.setattr(run_module, "_update_historical_outputs", lambda **_: [])
    monkeypatch.setattr(
        run_module,
        "_write_outputs",
        lambda **_: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )

    run_dir = run_pipeline(strict_config_path, output_dir=balanced_root / "run")
    expected_adjusted_total = pre_overlay_total + expected_repo_cash_total
    assert captured_adjusted["by_counterparty"] == {
        "Citibank": {"Cash": 0.0, "Notional": 100_000.0},
        "CIBC": {"Cash": 1_250_000.0, "Notional": 1_310_000.0},
        "ASL": {"Cash": 300_000.0, "Notional": 300_000.0},
        "South Street": {"Cash": 150_000.0, "Notional": 150_000.0},
    }
    assert captured_adjusted["total_notional"] == pytest.approx(expected_adjusted_total)
    adjusted_ch = run_module._records(balanced_parsed["all_programs"]["cprs_ch"])
    assert [row for row in adjusted_ch if row["Segment"] == "totals"] == pre_overlay_ch
    assert {
        row["Counterparty"]: row["Cash"] for row in adjusted_ch if row["Segment"] == "repo"
    } == {"Citigroup": 35_000.0, **fixture_repo_cash}

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    reconciliation = manifest["reconciliation_results"]
    assert reconciliation["status"] == "passed"
    assert reconciliation["fail_policy"] == "strict"
    assert reconciliation["total_gap_count"] == 0

    all_programs_recon = reconciliation["by_variant"]["all_programs"]
    sanity = all_programs_recon["class_breakdown_sanity_check"]
    assert sanity["status"] == "passed"
    assert sanity["reporting_basis"] == "post_repo_cash_overlay"
    assert sanity["included_class_columns"] == [
        "Cash",
        "TIPS",
        "Treasury",
        "Equity",
        "Commodity",
        "Currency",
    ]
    assert sanity["checked_row_count"] == 4
    assert sanity["inconsistent_row_count"] == 0
    assert sanity["out_of_bounds_row_count"] == 0

    totals_check = all_programs_recon["cprs_ch_totals_check"]
    assert totals_check["status"] == "passed"
    assert totals_check["reporting_basis"] == "post_repo_cash_overlay"
    assert totals_check["mosers_cprs_ch_total_notional"] == pytest.approx(expected_adjusted_total)
    assert totals_check["computed_total_notional"] == pytest.approx(expected_adjusted_total)
    assert totals_check["repo_cash_overlay_notional"] == pytest.approx(expected_repo_cash_total)
    assert totals_check["absolute_difference"] == pytest.approx(0.0)

    # Non-overlay variants keep the source reporting basis.
    ex_trend_recon = reconciliation["by_variant"]["ex_trend"]
    assert ex_trend_recon["class_breakdown_sanity_check"]["reporting_basis"] == "source"
    assert ex_trend_recon["cprs_ch_totals_check"]["reporting_basis"] == "source"

    # 2) Real shortfall control in strict mode: must still halt the monthly run.
    material_shortfall = 25_000.0
    shortfall_strict_root = tmp_path / "shortfall-strict"
    shortfall_strict_root.mkdir()
    shortfall_strict_config, shortfall_strict_parsed = _build_strict_repo_cash_pipeline_inputs(
        shortfall_strict_root,
        fail_policy="strict",
        daily_holdings_pdf=holdings_fixture,
        cibc_notional_shortfall=material_shortfall,
    )
    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: shortfall_strict_parsed)
    monkeypatch.setattr(run_module, "_compute_metrics", original_compute_metrics)

    with pytest.raises(RuntimeError, match="Pipeline failed during parse stage") as exc_info:
        run_pipeline(shortfall_strict_config, output_dir=shortfall_strict_root / "run")

    assert isinstance(exc_info.value.__cause__, ValueError)
    assert "Reconciliation strict mode failed" in str(exc_info.value.__cause__)
    assert "reconcile source totals/class breakdown values" in str(exc_info.value)

    # 3) Same real shortfall in warn mode: audit payload reports exact shortfall on post-overlay basis.
    shortfall_warn_root = tmp_path / "shortfall-warn"
    shortfall_warn_root.mkdir()
    shortfall_warn_config, shortfall_warn_parsed = _build_strict_repo_cash_pipeline_inputs(
        shortfall_warn_root,
        fail_policy="warn",
        daily_holdings_pdf=holdings_fixture,
        cibc_notional_shortfall=material_shortfall,
    )
    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: shortfall_warn_parsed)

    warn_run_dir = run_pipeline(shortfall_warn_config, output_dir=shortfall_warn_root / "run")
    warn_manifest = json.loads((warn_run_dir / "manifest.json").read_text(encoding="utf-8"))
    warn_recon = warn_manifest["reconciliation_results"]
    assert warn_recon["status"] == "failed"
    assert warn_recon["total_gap_count"] == 1

    warn_sanity = warn_recon["by_variant"]["all_programs"]["class_breakdown_sanity_check"]
    assert warn_sanity["status"] == "failed"
    assert warn_sanity["reporting_basis"] == "post_repo_cash_overlay"
    assert warn_sanity["inconsistent_row_count"] == 1
    assert warn_sanity["sample_issues"]["inconsistent_totals"] == [
        {
            "counterparty": "CIBC",
            "row_index": 2,
            "class_total": pytest.approx(1_310_000.0),
            "notional": pytest.approx(1_310_000.0 - material_shortfall),
            "absolute_difference": pytest.approx(material_shortfall),
        }
    ]
    warn_totals_check = warn_recon["by_variant"]["all_programs"]["cprs_ch_totals_check"]
    assert warn_totals_check["status"] == "informational"
    assert warn_totals_check["reporting_basis"] == "post_repo_cash_overlay"
    assert warn_totals_check["mosers_cprs_ch_total_notional"] == pytest.approx(
        expected_adjusted_total
    )
    assert warn_totals_check["computed_total_notional"] == pytest.approx(
        expected_adjusted_total - material_shortfall
    )
    assert warn_totals_check["absolute_difference"] == pytest.approx(material_shortfall)
    assert any(
        finding["code"] == "RECONCILIATION_GAPS" and finding["severity"] == "fail"
        for finding in warn_manifest["data_quality"]["findings"]
    )
    assert any(
        "Class breakdown sanity check failed" in warning for warning in warn_manifest["warnings"]
    )


def test_reconciliation_post_repo_cash_basis_handles_aliases_pre_rolled_cash_and_mosers_fallback() -> (
    None
):
    """Verify alias-matched Repo Cash, pre-rolled CPRS-CH Cash, and MOSERS-row fallback."""
    from counter_risk.compute.rollups import apply_repo_cash_to_totals
    from counter_risk.parsers.daily_holdings_pdf import parse_daily_holdings_pdf

    # Alias-matched Repo Cash from daily_holdings_sample_2.pdf (CIBC alias + new rows).
    sample_2 = parse_daily_holdings_pdf(Path("tests/fixtures/daily_holdings_sample_2.pdf"))
    assert sample_2 == {"Buckler": 175_500.0, "CIBC": 200_000.0, "Daiwa": 90_000.0}
    pre_totals = [
        {
            "counterparty": "Canadian Imperial Bank of Commerce",
            "TIPS": 10.0,
            "Treasury": 20.0,
            "Equity": 30.0,
            "Commodity": 0.0,
            "Currency": 0.0,
            "Notional": 60.0,
            "NotionalChange": 0.0,
        }
    ]
    pre_cprs_ch = [
        {
            "Segment": "totals",
            "Counterparty": "Canadian Imperial Bank of Commerce",
            "Cash": 0.0,
            "TIPS": 10.0,
            "Treasury": 20.0,
            "Equity": 30.0,
            "Commodity": 0.0,
            "Currency": 0.0,
            "Notional": 60.0,
        }
    ]
    adj_totals = apply_repo_cash_to_totals(pre_totals, sample_2)
    adj_cprs_ch = run_module._inject_repo_cash_into_cprs_ch(pre_cprs_ch, sample_2)

    sanity = run_module._evaluate_class_breakdown_sanity(
        parsed_sections={"totals": adj_totals},
        variant="all_programs",
        repo_cash_applied=True,
    )
    assert sanity["status"] == "passed"
    assert sanity["reporting_basis"] == "post_repo_cash_overlay"

    ch_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={"totals": adj_totals, "cprs_ch": adj_cprs_ch},
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True, "total_cash": sum(sample_2.values())},
    )
    assert ch_check["status"] == "passed"
    assert ch_check["reporting_basis"] == "post_repo_cash_overlay"
    assert ch_check["mosers_cprs_ch_total_notional"] == pytest.approx(465_560.0)
    assert ch_check["computed_total_notional"] == pytest.approx(465_560.0)
    assert ch_check["repo_cash_overlay_notional"] == pytest.approx(465_500.0)

    # Pre-rolled CPRS-CH Cash already reflected in Segment="totals" must not double-count.
    pre_rolled_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": [
                {
                    "counterparty": "CIBC",
                    "Cash": 50.0,
                    "TIPS": 10.0,
                    "Treasury": 0.0,
                    "Equity": 0.0,
                    "Commodity": 0.0,
                    "Currency": 0.0,
                    "Notional": 60.0,
                }
            ],
            "cprs_ch": [
                {"Segment": "repo", "Counterparty": "CIBC", "Cash": 50.0, "Notional": 50.0},
                {"Segment": "totals", "Counterparty": "CIBC", "Cash": 50.0, "Notional": 60.0},
            ],
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True},
    )
    assert pre_rolled_check["status"] == "passed"
    assert pre_rolled_check["mosers_cprs_ch_total_notional"] == pytest.approx(60.0)
    assert pre_rolled_check["computed_total_notional"] == pytest.approx(60.0)
    assert pre_rolled_check["repo_cash_overlay_notional"] == pytest.approx(0.0)

    # MOSERS Program row fallback when cprs_ch rows are absent aligns using repo_cash_summary.
    fixture_path = (
        Path("tests/fixtures") / "MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx"
    )
    fallback_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": [
                {"counterparty": "synthetic", "Cash": 1_000.0, "Notional": 50_110.0},
            ],
            "futures": [],
        },
        variant="all_programs",
        mosers_workbook_path=fixture_path,
        repo_cash_summary={"applied_to_totals": True, "total_cash": 1_000.0},
    )
    assert fallback_check["status"] == "passed"
    assert fallback_check["expected_total_source"] == "cprs_ch_mosers_program_row"
    assert fallback_check["reporting_basis"] == "post_repo_cash_overlay"
    assert fallback_check["mosers_cprs_ch_total_notional"] == pytest.approx(50_110.0)
    assert fallback_check["computed_total_notional"] == pytest.approx(50_110.0)
    assert fallback_check["repo_cash_overlay_notional"] == pytest.approx(1_000.0)


def test_reconciliation_basis_guards_zero_cash_case_insensitive_keys_and_non_totals_ch() -> None:
    """Zero-Cash non-overlay stays on source basis; case-insensitive and non-totals CH align."""
    from counter_risk.compute.rollups import apply_repo_cash_to_totals

    # 1) Zero Cash without overlay (all_programs and ex_trend) keeps source basis and ignores repo rows.
    for variant in ("all_programs", "ex_trend"):
        zero_cash_sections = {
            "totals": [
                {
                    "counterparty": "Citibank",
                    "Cash": 0.0,
                    "TIPS": 0.0,
                    "Treasury": 0.0,
                    "Equity": 100.0,
                    "Commodity": 0.0,
                    "Currency": 0.0,
                    "Notional": 100.0,
                }
            ],
            "cprs_ch": [
                {"Segment": "totals", "Counterparty": "Citigroup", "Cash": 0.0, "Notional": 100.0},
                {"Segment": "repo", "Counterparty": "Citigroup", "Cash": 35.0, "Notional": 35.0},
            ],
        }
        sanity = run_module._evaluate_class_breakdown_sanity(
            parsed_sections=zero_cash_sections,
            variant=variant,
            repo_cash_applied=False,
        )
        assert sanity["status"] == "passed"
        assert sanity["reporting_basis"] == "source"
        assert "Cash" not in sanity["included_class_columns"]

        ch_check = run_module._evaluate_cprs_ch_totals_reconciliation(
            parsed_sections=zero_cash_sections,
            variant=variant,
            mosers_workbook_path=None,
        )
        assert ch_check["status"] == "passed"
        assert ch_check["reporting_basis"] == "source"
        assert ch_check["mosers_cprs_ch_total_notional"] == pytest.approx(100.0)
        assert ch_check["computed_total_notional"] == pytest.approx(100.0)
        assert "repo_cash_overlay_notional" not in ch_check

    # 2) With a recorded overlay, fallback matching adjusts Cash-bearing rows and
    #    matches unmapped counterparties case-insensitively without double-counting pre-rolled Cash.
    mixed_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": [
                {"counterparty": "Citibank", "Cash": 0.0, "Notional": 100.0},
                {"counterparty": "BUCKLER", "Cash": 80.0, "Notional": 120.0},
            ],
            "cprs_ch": [
                {"Segment": "Totals", "Counterparty": "Citigroup", "Cash": 0.0, "Notional": 100.0},
                {"Segment": "Totals", "Counterparty": "Buckler", "Cash": 20.0, "Notional": 60.0},
                {"Segment": "repo", "Counterparty": "Citigroup", "Cash": 35.0, "Notional": 35.0},
                {"Segment": "repo", "Counterparty": "BUCKLER", "Cash": 80.0, "Notional": 80.0},
            ],
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True},
    )
    assert mixed_check["status"] == "passed"
    assert mixed_check["reporting_basis"] == "post_repo_cash_overlay"
    assert mixed_check["mosers_cprs_ch_total_notional"] == pytest.approx(220.0)
    assert mixed_check["computed_total_notional"] == pytest.approx(220.0)
    assert mixed_check["repo_cash_overlay_notional"] == pytest.approx(60.0)

    # 3) Non-totals CPRS-CH (swaps + repo only) with in-place repo update and appended repo row.
    overlay = {"CIBC": 200.0, "ASL": 300.0}
    adj_totals = apply_repo_cash_to_totals(
        [
            {
                "counterparty": "CIBC",
                "TIPS": 10.0,
                "Treasury": 20.0,
                "Equity": 30.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 60.0,
                "NotionalChange": 0.0,
            }
        ],
        overlay,
    )
    adj_ch = run_module._inject_repo_cash_into_cprs_ch(
        [
            {"Segment": "swaps", "Counterparty": "CIBC", "Cash": 0.0, "Notional": 60.0},
            {"Segment": "repo", "Counterparty": "CIBC", "Cash": 10.0, "Notional": 10.0},
        ],
        overlay,
    )
    non_totals_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": adj_totals,
            "cprs_ch": adj_ch,
            "repo_cash_overlay_counterparties": {"CIBC", "ASL"},
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True, "total_cash": 500.0},
    )
    assert non_totals_check["status"] == "passed"
    assert non_totals_check["reporting_basis"] == "post_repo_cash_overlay"
    assert non_totals_check["mosers_cprs_ch_total_notional"] == pytest.approx(560.0)
    assert non_totals_check["computed_total_notional"] == pytest.approx(560.0)
    assert non_totals_check["repo_cash_overlay_notional"] == pytest.approx(500.0)


@pytest.mark.parametrize("source_cash", [0.0, 10.0])
def test_reconciliation_source_cash_does_not_imply_a_repo_cash_overlay(source_cash: float) -> None:
    sections = {
        "totals": [{"counterparty": "CIBC", "Cash": source_cash, "TIPS": 100.0, "Notional": 100.0}],
        "cprs_ch": [
            {"Segment": "totals", "Counterparty": "CIBC", "Cash": source_cash, "Notional": 100.0},
            {"Segment": "repo", "Counterparty": "CIBC", "Cash": 35.0, "Notional": 35.0},
        ],
    }
    classes = run_module._evaluate_class_breakdown_sanity(
        parsed_sections=sections, variant="all_programs", repo_cash_applied=False
    )
    totals = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections=sections,
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": False},
    )
    assert classes["reporting_basis"] == totals["reporting_basis"] == "source"
    assert classes["status"] == totals["status"] == "passed"
    assert "Cash" not in classes["included_class_columns"]
    assert totals["mosers_cprs_ch_total_notional"] == totals["computed_total_notional"] == 100.0
    assert "repo_cash_overlay_notional" not in totals


@pytest.mark.parametrize("case", ["signed_exposure", "ch_only_position"])
def test_strict_repo_cash_reconciliation_retains_source_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import pandas as pd

    config_path, parsed = _build_strict_repo_cash_pipeline_inputs(
        tmp_path,
        fail_policy="strict",
        daily_holdings_pdf=Path("tests/fixtures/daily_holdings_sample_1.pdf").resolve(),
    )
    all_programs = parsed["all_programs"]
    cprs = all_programs["cprs_ch"]
    if case == "signed_exposure":
        fcm = all_programs["totals"]
        fields = ["TIPS", "Treasury", "Equity", "Notional"]
        fcm.loc[fcm["counterparty"] == "CIBC", fields] = [
            -10_000.0,
            -20_000.0,
            -30_000.0,
            -60_000.0,
        ]
        cprs.loc[cprs["Counterparty"] == "CIBC", fields] = [
            -10_000.0,
            -20_000.0,
            -30_000.0,
            -60_000.0,
        ]
        expected = 1_740_000.0
    else:
        direct = cprs[cprs["Counterparty"] == "CIBC"].copy()
        direct.loc[:, ["Counterparty", "Notional"]] = ["ASL", 500_000.0]
        all_programs["cprs_ch"] = pd.concat([cprs, direct], ignore_index=True)
        expected = 1_860_000.0

    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: parsed)
    monkeypatch.setattr(run_module, "_update_historical_outputs", lambda **_: [])
    monkeypatch.setattr(
        run_module,
        "_write_outputs",
        lambda **_: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )
    run_dir = run_pipeline(config_path, output_dir=tmp_path / "run")
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    checks = manifest["reconciliation_results"]["by_variant"]["all_programs"]
    assert checks["class_breakdown_sanity_check"]["status"] == "passed"
    totals = checks["cprs_ch_totals_check"]
    assert totals["reporting_basis"] == "post_repo_cash_overlay"
    assert totals["mosers_cprs_ch_total_notional"] == totals["computed_total_notional"] == expected


def _run_orphan_repo_cash_override_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_policy: Literal["warn", "strict"],
    override_rows: str,
) -> tuple[Path, dict[str, dict[str, Any]], dict[str, Any]]:
    overrides_path = tmp_path / "cash-overrides.csv"
    overrides_path.write_text(f"counterparty,cash_value,note\n{override_rows}", encoding="utf-8")
    config_path, parsed = _build_strict_repo_cash_pipeline_inputs(
        tmp_path,
        fail_policy=fail_policy,
        daily_holdings_pdf=Path("tests/fixtures/daily_holdings_sample_1.pdf").resolve(),
        cash_overrides_csv=overrides_path,
    )
    captured: dict[str, Any] = {}
    original_compute_metrics = run_module._compute_metrics

    def _capture_metrics(
        parsed_by_variant: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        rows = run_module._records(parsed_by_variant["all_programs"]["totals"])
        captured["cash_by_counterparty"] = {
            row["counterparty"]: run_module._row_numeric_value(row, aliases=("Cash", "cash"))
            for row in rows
        }
        return original_compute_metrics(parsed_by_variant)

    monkeypatch.setattr(run_module, "_parse_inputs", lambda _: parsed)
    monkeypatch.setattr(run_module, "_compute_metrics", _capture_metrics)
    monkeypatch.setattr(run_module, "_update_historical_outputs", lambda **_: [])
    monkeypatch.setattr(
        run_module,
        "_write_outputs",
        lambda **_: (
            [],
            run_module.PptProcessingResult(status=run_module.PptProcessingStatus.SKIPPED),
        ),
    )
    return config_path, parsed, captured


def test_orphan_repo_cash_override_strict_fails_before_updating_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, parsed, captured = _run_orphan_repo_cash_override_case(
        tmp_path,
        monkeypatch,
        fail_policy="strict",
        override_rows="UnknownBank,99.0,stale override\n",
    )
    pre_totals = run_module._records(parsed["all_programs"]["totals"])
    pre_cprs_ch = run_module._records(parsed["all_programs"]["cprs_ch"])
    output_dir = tmp_path / "run"

    with pytest.raises(RuntimeError, match="Pipeline failed during parse stage") as exc_info:
        run_pipeline(config_path, output_dir=output_dir)

    cause = exc_info.value.__cause__
    assert isinstance(cause, ValueError)
    assert "not found in base source" in str(cause)
    assert "UnknownBank" in str(cause)
    # The overlay never ran: totals and CPRS-CH are untouched and nothing was published.
    assert captured == {}
    assert run_module._records(parsed["all_programs"]["totals"]) == pre_totals
    assert run_module._records(parsed["all_programs"]["cprs_ch"]) == pre_cprs_ch
    assert "repo_cash_overlay_counterparties" not in parsed["all_programs"]
    assert not (output_dir / "manifest.json").exists()


def test_orphan_repo_cash_override_warn_keeps_warning_and_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _parsed, captured = _run_orphan_repo_cash_override_case(
        tmp_path,
        monkeypatch,
        fail_policy="warn",
        override_rows="UnknownBank,99.0,stale override\n",
    )

    run_dir = run_pipeline(config_path, output_dir=tmp_path / "run")

    message = "Override file contains counterparties not found in base source: UnknownBank."
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = manifest["repo_cash_summary"]
    assert summary["orphan_override_counterparties"] == ["UnknownBank"]
    assert {
        "code": "orphan_override_counterparties",
        "severity": "warn",
        "message": message,
    } in summary["reconciliation_findings"]
    assert message in manifest["warnings"]
    assert summary["applied_override_count"] == 1
    assert summary["total_cash"] == pytest.approx(1_700_099.0)
    assert captured["cash_by_counterparty"] == {
        "Citibank": 0.0,
        "CIBC": 1_250_000.0,
        "ASL": 300_000.0,
        "South Street": 150_000.0,
        "UnknownBank": 99.0,
    }


def test_orphan_repo_cash_override_control_existing_counterparty_runs_in_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, _parsed, captured = _run_orphan_repo_cash_override_case(
        tmp_path,
        monkeypatch,
        fail_policy="strict",
        override_rows="CIBC,1000000.0,desk correction\n",
    )

    run_dir = run_pipeline(config_path, output_dir=tmp_path / "run")

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = manifest["repo_cash_summary"]
    assert summary["orphan_override_counterparties"] == []
    assert not any(
        finding["code"] == "orphan_override_counterparties"
        for finding in summary["reconciliation_findings"]
    )
    assert summary["applied_override_count"] == 1
    assert summary["total_cash"] == pytest.approx(1_450_000.0)
    assert captured["cash_by_counterparty"] == {
        "Citibank": 0.0,
        "CIBC": 1_000_000.0,
        "ASL": 300_000.0,
        "South Street": 150_000.0,
    }
    assert manifest["reconciliation_results"]["status"] == "passed"


def test_reconciliation_post_repo_cash_edge_cases_non_totals_source_scope_direct_sanity_and_case_folding() -> (
    None
):
    """Non-totals CH with source_totals, direct post-overlay sanity, and case-folded repo inject."""
    from counter_risk.compute.rollups import apply_repo_cash_to_totals

    # 1) Non-totals CPRS-CH (swaps + repo + direct-CH futures for appended counterparty) with
    #    source_totals passed (the run_pipeline path): overlay-appended ASL repo is included while
    #    direct-CH ASL futures stays excluded from FCM scope.
    source_totals = [
        {
            "counterparty": "CIBC",
            "TIPS": 10.0,
            "Treasury": 20.0,
            "Equity": 30.0,
            "Commodity": 0.0,
            "Currency": 0.0,
            "Notional": 60.0,
            "NotionalChange": 0.0,
        }
    ]
    overlay = {"CIBC": 200.0, "ASL": 300.0}
    adj_totals = apply_repo_cash_to_totals(source_totals, overlay)
    adj_ch = run_module._inject_repo_cash_into_cprs_ch(
        [
            {"Segment": "swaps", "Counterparty": "CIBC", "Cash": 0.0, "Notional": 60.0},
            {"Segment": "repo", "Counterparty": "CIBC", "Cash": 10.0, "Notional": 10.0},
            {"Segment": "futures", "Counterparty": "ASL", "Cash": 0.0, "Notional": 500.0},
        ],
        overlay,
    )
    non_totals_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": adj_totals,
            "cprs_ch": adj_ch,
            "repo_cash_overlay_counterparties": {"cibc", "asl"},
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True, "total_cash": 500.0},
        source_totals=source_totals,
    )
    assert non_totals_check["status"] == "passed"
    assert non_totals_check["reporting_basis"] == "post_repo_cash_overlay"
    assert non_totals_check["mosers_cprs_ch_total_notional"] == pytest.approx(560.0)
    assert non_totals_check["computed_total_notional"] == pytest.approx(560.0)
    assert non_totals_check["repo_cash_overlay_notional"] == pytest.approx(500.0)

    # 2) Direct _evaluate_class_breakdown_sanity without source_totals still recovers source
    #    notional for non-cash component bounds: signed exposures pass, true out-of-bounds fails.
    signed_sanity = run_module._evaluate_class_breakdown_sanity(
        parsed_sections={
            "totals": [
                {
                    "counterparty": "CIBC",
                    "Cash": 50_000.0,
                    "TIPS": -10_000.0,
                    "Treasury": -20_000.0,
                    "Equity": -30_000.0,
                    "Commodity": 0.0,
                    "Currency": 0.0,
                    "Notional": -10_000.0,
                }
            ]
        },
        variant="all_programs",
        repo_cash_applied=True,
    )
    assert signed_sanity["status"] == "passed"
    assert signed_sanity["out_of_bounds_row_count"] == 0

    out_of_bounds_sanity = run_module._evaluate_class_breakdown_sanity(
        parsed_sections={
            "totals": [
                {
                    "counterparty": "CIBC",
                    "Cash": 1_250_000.0,
                    "TIPS": 10_000.0,
                    "Treasury": 0.0,
                    "Equity": 50_000.0,
                    "Commodity": 0.0,
                    "Currency": 0.0,
                    "Notional": 1_285_000.0,
                }
            ]
        },
        variant="all_programs",
        repo_cash_applied=True,
    )
    assert out_of_bounds_sanity["status"] == "failed"
    assert out_of_bounds_sanity["inconsistent_row_count"] == 1
    assert out_of_bounds_sanity["out_of_bounds_row_count"] == 1
    assert out_of_bounds_sanity["sample_issues"]["out_of_bounds"][0]["notional"] == pytest.approx(
        35_000.0
    )

    # 3) _inject_repo_cash_into_cprs_ch collapses case-variant unmapped Repo counterparties so
    #    reconciliation does not double-count pre-existing Repo Cash.
    buckler_ch = run_module._inject_repo_cash_into_cprs_ch(
        [
            {"Segment": "totals", "Counterparty": "Buckler", "Cash": 0.0, "Notional": 40.0},
            {"Segment": "repo", "Counterparty": "Buckler", "Cash": 10.0, "Notional": 10.0},
        ],
        {"BUCKLER": 175_500.0},
    )
    assert [row for row in buckler_ch if row["Segment"] == "repo"] == [
        {"Segment": "repo", "Counterparty": "Buckler", "Cash": 175_500.0, "Notional": 10.0}
    ]
    buckler_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": [{"counterparty": "Buckler", "Cash": 175_500.0, "Notional": 175_540.0}],
            "cprs_ch": buckler_ch,
            "repo_cash_overlay_counterparties": {"buckler"},
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True, "total_cash": 175_500.0},
        source_totals=[{"counterparty": "Buckler", "Notional": 40.0}],
    )
    assert buckler_check["status"] == "passed"
    assert buckler_check["mosers_cprs_ch_total_notional"] == pytest.approx(175_540.0)
    assert buckler_check["computed_total_notional"] == pytest.approx(175_540.0)
    assert buckler_check["repo_cash_overlay_notional"] == pytest.approx(175_500.0)


def test_reconciliation_post_repo_cash_non_totals_non_cash_repo_summary_fallback_and_case_folded_totals() -> (
    None
):
    """Verify non-cash repo rows, no-repo-row summary fallback, and case-folded totals overlay."""
    from counter_risk.compute.rollups import apply_repo_cash_to_totals

    # 1) Non-totals CPRS-CH where an existing repo row carries non-cash TIPS/Treasury exposure
    #    (matching real MOSERS CPRS-CH exports): overlay Cash must preserve non-cash notional.
    ms_source_totals = [
        {
            "counterparty": "Morgan Stanley",
            "TIPS": 17_050.0,
            "Treasury": 17_060.0,
            "Equity": 0.0,
            "Commodity": 0.0,
            "Currency": 0.0,
            "Notional": 34_110.0,
            "NotionalChange": 0.0,
        }
    ]
    ms_overlay = {"Morgan Stanley": 100_000.0}
    ms_adj_totals = apply_repo_cash_to_totals(ms_source_totals, ms_overlay)
    ms_adj_ch = run_module._inject_repo_cash_into_cprs_ch(
        [
            {
                "Segment": "repo",
                "Counterparty": "Morgan Stanley",
                "Cash": 0.0,
                "TIPS": 17_050.0,
                "Treasury": 17_060.0,
                "Equity": 0.0,
                "Commodity": 0.0,
                "Currency": 0.0,
                "Notional": 34_110.0,
            }
        ],
        ms_overlay,
    )
    ms_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": ms_adj_totals,
            "cprs_ch": ms_adj_ch,
            "repo_cash_overlay_counterparties": {"morgan stanley"},
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True, "total_cash": 100_000.0},
        source_totals=ms_source_totals,
    )
    assert ms_check["status"] == "passed"
    assert ms_check["reporting_basis"] == "post_repo_cash_overlay"
    assert ms_check["mosers_cprs_ch_total_notional"] == pytest.approx(134_110.0)
    assert ms_check["computed_total_notional"] == pytest.approx(134_110.0)
    assert ms_check["repo_cash_overlay_notional"] == pytest.approx(100_000.0)

    # 2) Non-empty CPRS-CH without repo rows still aligns on post-overlay basis via summary total,
    #    net of any pre-rolled primary Cash, and rejects non-finite summary totals.
    no_repo_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": [
                {"counterparty": "Citibank", "Cash": 0.0, "Notional": 100_000.0},
                {"counterparty": "CIBC", "Cash": 1_250_000.0, "Notional": 1_310_000.0},
            ],
            "cprs_ch": [
                {
                    "Segment": "totals",
                    "Counterparty": "Citigroup",
                    "Cash": 0.0,
                    "Notional": 100_000.0,
                },
                {
                    "Segment": "totals",
                    "Counterparty": "CIBC",
                    "Cash": 20_000.0,
                    "Notional": 80_000.0,
                },
            ],
            "repo_cash_overlay_counterparties": {"cibc"},
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True, "total_cash": 1_250_000.0},
    )
    assert no_repo_check["status"] == "passed"
    assert no_repo_check["reporting_basis"] == "post_repo_cash_overlay"
    assert no_repo_check["mosers_cprs_ch_total_notional"] == pytest.approx(1_410_000.0)
    assert no_repo_check["computed_total_notional"] == pytest.approx(1_410_000.0)
    assert no_repo_check["repo_cash_overlay_notional"] == pytest.approx(1_230_000.0)

    bad_summary_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": [{"counterparty": "CIBC", "Cash": 100.0, "Notional": 160.0}],
            "cprs_ch": [
                {"Segment": "totals", "Counterparty": "CIBC", "Cash": 0.0, "Notional": 60.0}
            ],
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True, "total_cash": float("nan")},
    )
    assert bad_summary_check["status"] == "failed"
    assert "non-finite Repo Cash summary total" in bad_summary_check["message"]

    # 3) End-to-end unmapped case-variant counterparty updates one totals row and reconciles.
    buckler_source = [
        {
            "counterparty": "Buckler",
            "TIPS": 10.0,
            "Treasury": 30.0,
            "Equity": 0.0,
            "Commodity": 0.0,
            "Currency": 0.0,
            "Notional": 40.0,
            "NotionalChange": 0.0,
        }
    ]
    buckler_totals = apply_repo_cash_to_totals(buckler_source, {"BUCKLER": 175_500.0})
    buckler_rows = run_module._records(buckler_totals)
    assert len(buckler_rows) == 1
    assert buckler_rows[0]["counterparty"] == "Buckler"
    assert float(buckler_rows[0]["Notional"]) == pytest.approx(175_540.0)

    buckler_sanity = run_module._evaluate_class_breakdown_sanity(
        parsed_sections={"totals": buckler_totals},
        variant="all_programs",
        repo_cash_applied=True,
        source_totals=buckler_source,
    )
    assert buckler_sanity["status"] == "passed"
    assert buckler_sanity["reporting_basis"] == "post_repo_cash_overlay"
    assert buckler_sanity["checked_row_count"] == 1

    # 4) Case-variant overlay keys accumulate consistently across totals, CPRS-CH Repo, and reconciliation.
    variant_overlay = {"Buckler": 100.0, "BUCKLER": 200.0}
    variant_totals = apply_repo_cash_to_totals(buckler_source, variant_overlay)
    variant_ch = run_module._inject_repo_cash_into_cprs_ch(
        [
            {"Segment": "totals", "Counterparty": "Buckler", "Cash": 0.0, "Notional": 40.0},
            {"Segment": "repo", "Counterparty": "Buckler", "Cash": 10.0, "Notional": 10.0},
        ],
        variant_overlay,
    )
    assert [row for row in variant_ch if row["Segment"] == "repo"] == [
        {"Segment": "repo", "Counterparty": "Buckler", "Cash": 300.0, "Notional": 10.0}
    ]
    appended_variant_ch = run_module._inject_repo_cash_into_cprs_ch([], variant_overlay)
    assert len(appended_variant_ch) == 1
    assert appended_variant_ch[0]["Counterparty"] == "Buckler"
    assert appended_variant_ch[0]["Cash"] == pytest.approx(300.0)
    assert appended_variant_ch[0]["Notional"] == pytest.approx(300.0)

    variant_sanity = run_module._evaluate_class_breakdown_sanity(
        parsed_sections={"totals": variant_totals},
        variant="all_programs",
        repo_cash_applied=True,
        source_totals=buckler_source,
    )
    assert variant_sanity["status"] == "passed"
    assert variant_sanity["reporting_basis"] == "post_repo_cash_overlay"

    variant_check = run_module._evaluate_cprs_ch_totals_reconciliation(
        parsed_sections={
            "totals": variant_totals,
            "cprs_ch": variant_ch,
            "repo_cash_overlay_counterparties": {"buckler"},
        },
        variant="all_programs",
        mosers_workbook_path=None,
        repo_cash_summary={"applied_to_totals": True, "total_cash": 300.0},
        source_totals=buckler_source,
    )
    assert variant_check["status"] == "passed"
    assert variant_check["reporting_basis"] == "post_repo_cash_overlay"
    assert variant_check["mosers_cprs_ch_total_notional"] == pytest.approx(340.0)
    assert variant_check["computed_total_notional"] == pytest.approx(340.0)
    assert variant_check["repo_cash_overlay_notional"] == pytest.approx(300.0)
