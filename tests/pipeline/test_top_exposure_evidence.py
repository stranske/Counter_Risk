"""Evidence provenance contract for manifest top exposure facts."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from counter_risk.config import WorkflowConfig
from counter_risk.observability.langsmith_fleet import FleetRunContext, build_fleet_records
from counter_risk.pipeline import run as run_module
from counter_risk.pipeline.manifest import ManifestBuilder, manifest_top_exposure
from counter_risk.pipeline.manifest_schema import validate_manifest


def _contains_key(value: Any, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_contains_key(child, key) for child in value.values())
    if isinstance(value, list):
        return any(_contains_key(child, key) for child in value)
    return False


class _FakeDataFrame:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self._records = [dict(record) for record in records]

    def to_dict(self, orient: str = "records") -> list[dict[str, Any]]:
        if orient != "records":
            raise ValueError("Only records orient is supported")
        return [dict(record) for record in self._records]


def _make_config(tmp_path: Path) -> WorkflowConfig:
    return WorkflowConfig(
        as_of_date=date(2026, 2, 13),
        mosers_all_programs_xlsx=tmp_path / "all.xlsx",
        mosers_ex_trend_xlsx=tmp_path / "ex.xlsx",
        mosers_trend_xlsx=tmp_path / "trend.xlsx",
        hist_all_programs_3yr_xlsx=tmp_path / "hist-all.xlsx",
        hist_ex_llc_3yr_xlsx=tmp_path / "hist-ex.xlsx",
        hist_llc_3yr_xlsx=tmp_path / "hist-trend.xlsx",
        monthly_pptx=tmp_path / "monthly.pptx",
        output_root=tmp_path / "output-root",
    )


def test_top_exposures_carry_source_evidence_that_validates_in_manifest(
    tmp_path: Path,
) -> None:
    """Top exposure facts point back to a manifest input hash source."""

    top_exposures, top_changes = run_module._compute_metrics(
        {
            "all_programs": {
                "totals": _FakeDataFrame(
                    [
                        {
                            "counterparty": "Alpha Bank",
                            "Notional": 100.0,
                            "NotionalChange": 3.0,
                            "source_evidence": {
                                "sheet": "CPRS - FCM",
                                "row": 42,
                                "method": "nisa_parser",
                            },
                        }
                    ]
                ),
            }
        }
    )
    entry = top_exposures["all_programs"][0]
    evidence = entry["evidence"]

    assert entry["notional"] == 100.0
    assert top_changes["all_programs"] == [{"counterparty": "Alpha Bank", "notional_change": 3.0}]
    assert evidence["source_id"] == "mosers_all_programs_xlsx"
    assert evidence["sheet"] == "CPRS - FCM"
    assert evidence["row"] == 42
    assert evidence["method"] == "nisa_parser"

    run_dir = tmp_path / "runs" / "2026-02-13"
    run_dir.mkdir(parents=True)
    workbook_path = run_dir / "Historical Counterparty Risk Graphs - All Programs 3 Year.xlsx"
    workbook_path.write_bytes(b"hist")
    builder = ManifestBuilder(
        config=_make_config(tmp_path),
        as_of_date=date(2026, 2, 13),
        run_date=date(2026, 2, 14),
    )
    manifest = builder.build(
        run_dir=run_dir,
        input_hashes={"mosers_all_programs_xlsx": "sha256"},
        output_paths=[Path(workbook_path.name)],
        top_exposures=top_exposures,
        top_changes_per_variant=top_changes,
        warnings=[],
    )

    assert evidence["source_id"] in manifest["input_hashes"]
    is_valid, reason = validate_manifest(manifest)
    assert is_valid, reason
    assert reason is None


def test_repeated_labels_keep_their_workbook_rows_after_overlay_and_ranking(tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    fixtures = Path(__file__).resolve().parents[1] / "fixtures"
    workbook_name = "MOSERS Counterparty Risk Summary 12-31-2025 - {}.xlsx"
    workbook_path = tmp_path / workbook_name.format("All Programs")
    workbook = openpyxl.load_workbook(fixtures / workbook_path.name)
    del workbook["CPRS - FCM"]
    sheet = workbook.create_sheet("CPRS - FCM")
    sheet.append(
        [
            "Counterparty/ FCM",
            "TIPS",
            "Treasury",
            "Equity",
            "Commodity",
            "Currency",
            "Notional",
            "Notional change",
        ]
    )
    sheet["A3"] = "Total by Counterparty/ FCM"
    sheet["A5"], sheet["G5"], sheet["H5"] = "Alpha Bank", 80, 3
    sheet["A9"], sheet["G9"], sheet["H9"] = "Alpha Bank", 200, -4
    workbook.save(workbook_path)
    workbook.close()

    input_paths = {
        "mosers_all_programs_xlsx": workbook_path,
        "mosers_ex_trend_xlsx": fixtures / workbook_name.format("Ex Trend"),
        "mosers_trend_xlsx": fixtures / workbook_name.format("Trend"),
    }
    parsed = run_module._parse_inputs(input_paths)
    cash_source = tmp_path / "cash.csv"
    cash_source.write_text(
        "counterparty,cash_value\nAlpha Bank,30\nCash Only Bank,40\n", encoding="utf-8"
    )
    config = _make_config(tmp_path).model_copy(
        update={"cash_source_type": "csv", "cash_source_path": cash_source, **input_paths}
    )
    overlay = run_module._apply_daily_holdings_repo_cash(
        config=config, parsed_by_variant=parsed, warnings=[]
    )
    assert overlay["applied_to_totals"] is True
    exposures, changes = run_module._compute_metrics(parsed)
    builder = ManifestBuilder(
        config=config, as_of_date=date(2026, 2, 13), run_date=date(2026, 2, 14)
    )
    manifest = builder.build(
        run_dir=tmp_path,
        input_hashes=dict.fromkeys(input_paths, "sha256"),
        output_paths=[],
        top_exposures=exposures,
        top_changes_per_variant=changes,
        warnings=[],
    )
    path = builder.write(run_dir=tmp_path, manifest=manifest)
    saved = json.loads(path.read_text(encoding="utf-8"))
    entries = saved["top_exposures"]["all_programs"]
    assert [(entry["counterparty"], entry["notional"]) for entry in entries] == [
        ("Alpha Bank", 230.0),
        ("Alpha Bank", 80.0),
        ("Cash Only Bank", 40.0),
    ]
    assert [entry["evidence"]["row"] for entry in entries] == [9, 5, None]
    for entry, cash_amount in zip(entries[:2], (30, 0), strict=True):
        evidence = entry["evidence"]
        assert evidence["source_id"] == "mosers_all_programs_xlsx"
        assert evidence["sheet"] == sheet.title
        assert sheet[f"G{evidence['row']}"].value + cash_amount == entry["notional"]
    assert entries[2]["evidence"] == {
        "source_id": "mosers_all_programs_xlsx",
        "sheet": None,
        "row": None,
        "method": "nisa_parser",
        "confidence": None,
    }
    assert saved["top_changes_per_variant"]["all_programs"] == [
        {"counterparty": "Cash Only Bank", "notional_change": 40.0},
        {"counterparty": "Alpha Bank", "notional_change": 26.0},
        {"counterparty": "Alpha Bank", "notional_change": 3.0},
    ]


def test_manifest_top_exposure_nan_source_evidence_yields_null_coordinates() -> None:
    entry = manifest_top_exposure(
        variant="all_programs",
        counterparty="Alpha Bank",
        notional=100.0,
        source_evidence=float("nan"),
    )
    assert entry["evidence"]["sheet"] is None
    assert entry["evidence"]["row"] is None


def test_manifest_top_exposure_rejects_non_mapping_source_evidence() -> None:
    with pytest.raises(TypeError, match="source_evidence must be a mapping"):
        manifest_top_exposure(
            variant="all_programs",
            counterparty="Alpha Bank",
            notional=100.0,
            source_evidence=["CPRS - FCM", 42],
        )


def test_langsmith_fleet_records_do_not_export_evidence_fields() -> None:
    """Local evidence provenance stays out of dashboard-safe LangSmith records."""

    records = build_fleet_records(
        context=FleetRunContext(
            run_id="run-123",
            as_of_date="2026-02-13",
            scenario="fixture",
        ),
        data_quality_status="info",
        risk_proxy_status="success",
        concentration_metric_count=1,
        limit_breach_count=0,
        report_artifacts=["manifest.json"],
    )

    assert not _contains_key(records, "source_id")
    assert not _contains_key(records, "evidence")
