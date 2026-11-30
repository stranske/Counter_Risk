"""Tests for XLSM artifact generation from the base template."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path
from zipfile import ZipFile

import pytest

from counter_risk.build import xlsm


def _write_legacy_template(path: Path) -> None:
    """Create the supported two-sheet template that predates Config inputs."""
    omitted_sheets = {"xl/worksheets/sheet3.xml", "xl/worksheets/sheet4.xml"}
    with (
        ZipFile("assets/templates/counter_risk_template.xlsm") as source,
        ZipFile(path, "w") as output,
    ):
        for info in source.infolist():
            if info.filename in omitted_sheets:
                continue
            data = source.read(info.filename)
            if info.filename == "xl/workbook.xml":
                data = re.sub(rb'    <sheet name="(?:Settings|Config)"[^>]*/>\n', b"", data)
                data = re.sub(rb"  <definedNames>.*?</definedNames>\n", b"", data, flags=re.DOTALL)
            elif info.filename == "xl/_rels/workbook.xml.rels":
                data = re.sub(
                    rb'  <Relationship Id="rId\d+"[^>]*Target="worksheets/sheet[34]\.xml"/>\n',
                    b"",
                    data,
                )
            elif info.filename == "[Content_Types].xml":
                data = re.sub(
                    rb'  <Override PartName="/xl/worksheets/sheet[34]\.xml"[^>]*/>\n',
                    b"",
                    data,
                )
            output.writestr(info, data)


@pytest.mark.parametrize("via_cli", [False, True])
def test_config_sheet_injection_preserves_legacy_workbook_and_is_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], via_cli: bool
) -> None:
    import openpyxl

    path = tmp_path / "legacy.xlsm"
    _write_legacy_template(path)
    with ZipFile(path) as archive:
        original = {
            info.filename: (info, archive.read(info.filename)) for info in archive.infolist()
        }

    if via_cli:
        assert xlsm.main(["--template-path", str(path), "--inject-config-sheet"]) == 0
        assert capsys.readouterr().out == f"Config sheet injected into: {path}\n"
    else:
        xlsm.inject_config_sheet(path)

    workbook = openpyxl.load_workbook(path, keep_vba=True)
    try:
        assert workbook.sheetnames == ["Runner", "ControlData", "Config"]
        assert workbook["Config"]["A1"].value == "Counter Risk — File Path Configuration"
        expected_labels = [
            "MOSERS All Programs (.xlsx)",
            "MOSERS Ex-Trend (.xlsx)",
            "MOSERS Trend (.xlsx)",
            "Historical All Programs – 3yr (.xlsx)",
            "Historical Ex-LLC – 3yr (.xlsx)",
            "Historical LLC – 3yr (.xlsx)",
            "Monthly Report Template (.pptx)",
        ]
        for row, label in enumerate(expected_labels, start=4):
            assert workbook["Config"].cell(row, 1).value == label
            assert workbook["Config"].cell(row, 2).value is None
        assert {
            name: list(value.destinations) for name, value in workbook.defined_names.items()
        } == {
            "RunnerConfig_MosersAllPrograms": [("Config", "$B$4")],
            "RunnerConfig_MosersExTrend": [("Config", "$B$5")],
            "RunnerConfig_MosersTrend": [("Config", "$B$6")],
            "RunnerConfig_HistAllPrograms3yr": [("Config", "$B$7")],
            "RunnerConfig_HistExLlc3yr": [("Config", "$B$8")],
            "RunnerConfig_HistLlc3yr": [("Config", "$B$9")],
            "RunnerConfig_MonthlyPptx": [("Config", "$B$10")],
        }
    finally:
        workbook.close()

    modified_parts = {"xl/workbook.xml", "xl/_rels/workbook.xml.rels", "[Content_Types].xml"}
    with ZipFile(path) as archive:
        assert set(archive.namelist()) == {*original, "xl/worksheets/sheet3.xml"}
        for name, (info, data) in original.items():
            if name not in modified_parts:
                assert archive.read(name) == data
            assert archive.getinfo(name).date_time == info.date_time
            assert archive.getinfo(name).compress_type == info.compress_type

    injected = path.read_bytes()
    xlsm.inject_config_sheet(path)
    assert path.read_bytes() == injected


def _read_zip_text(path: Path, member: str) -> str:
    with ZipFile(path) as workbook, workbook.open(member) as handle:
        return handle.read().decode("utf-8", errors="ignore")


def test_build_xlsm_artifact_copies_template_and_keeps_required_excel_parts(tmp_path: Path) -> None:
    output_path = tmp_path / "Runner.generated.xlsm"

    built = xlsm.build_xlsm_artifact(
        template_path=Path("assets/templates/counter_risk_template.xlsm"),
        output_path=output_path,
        as_of_date=date(2026, 1, 31),
        run_date=datetime(2026, 2, 26, 12, 0, tzinfo=UTC),
        version="1.2.3",
    )

    assert built == output_path
    assert built.is_file()
    with ZipFile(built) as workbook:
        members = set(workbook.namelist())
    assert "[Content_Types].xml" in members
    assert "xl/workbook.xml" in members
    assert "xl/worksheets/sheet1.xml" in members
    assert "xl/worksheets/sheet2.xml" in members
    assert "xl/vbaProject.bin" in members
    assert "docProps/core.xml" in members


def test_build_xlsm_artifact_keeps_runner_controls_and_month_selector(tmp_path: Path) -> None:
    output_path = tmp_path / "Runner.generated.xlsm"

    xlsm.build_xlsm_artifact(
        template_path=Path("assets/templates/counter_risk_template.xlsm"),
        output_path=output_path,
        as_of_date=date(2026, 1, 31),
        run_date=datetime(2026, 2, 26, 12, 0, tzinfo=UTC),
        version="1.2.3",
    )

    workbook_xml = _read_zip_text(output_path, "xl/workbook.xml")
    runner_sheet_xml = _read_zip_text(output_path, "xl/worksheets/sheet1.xml")
    control_data_xml = _read_zip_text(output_path, "xl/worksheets/sheet2.xml")

    assert 'sheet name="Runner"' in workbook_xml
    assert 'sheet name="ControlData"' in workbook_xml
    assert "Run All" in runner_sheet_xml
    assert "Run Ex Trend" in runner_sheet_xml
    assert "Run Trend" in runner_sheet_xml
    assert "Open Output Folder" in runner_sheet_xml
    assert 'sqref="B3"' in runner_sheet_xml
    assert "ControlData!$A$2:$A$193" in runner_sheet_xml
    assert "MonthEnd" in control_data_xml


def test_build_xlsm_artifact_injects_metadata_into_core_properties(tmp_path: Path) -> None:
    output_path = tmp_path / "Runner.generated.xlsm"

    xlsm.build_xlsm_artifact(
        template_path=Path("assets/templates/counter_risk_template.xlsm"),
        output_path=output_path,
        as_of_date=date(2026, 1, 31),
        run_date=datetime(2026, 2, 26, 12, 34, 56, tzinfo=UTC),
        version="9.9.9",
    )

    core_xml = _read_zip_text(output_path, "docProps/core.xml")
    assert "Counter Risk Runner" in core_xml
    assert "as_of_date=2026-01-31" in core_xml
    assert "version=9.9.9" in core_xml
    assert "2026-02-26T12:34:56Z" in core_xml


def test_build_xlsm_artifact_retains_runnerlaunch_vba_markers(tmp_path: Path) -> None:
    template_path = Path("assets/templates/counter_risk_template.xlsm")
    output_path = tmp_path / "Runner.generated.xlsm"

    xlsm.build_xlsm_artifact(
        template_path=template_path,
        output_path=output_path,
        as_of_date=date(2026, 1, 31),
        run_date=datetime(2026, 2, 26, 12, 0, tzinfo=UTC),
        version="1.2.3",
    )

    with ZipFile(template_path) as template_wb, ZipFile(output_path) as generated_wb:
        assert generated_wb.read("xl/vbaProject.bin") == template_wb.read("xl/vbaProject.bin")

    # Extract the VBA module from the generated workbook
    from scripts import extract_vba_modules

    template_modules = extract_vba_modules.extract_modules_from_workbook(template_path)
    modules = extract_vba_modules.extract_modules_from_workbook(output_path)

    assert "RunnerLaunch" in modules
    module_text = modules["RunnerLaunch"]
    template_text = template_modules["RunnerLaunch"]

    assert 'Attribute VB_Name = "RunnerLaunch"' in module_text
    assert "Public Sub RunAll_Click()" in module_text
    assert "Public Sub RunExTrend_Click()" in module_text
    assert "Public Sub RunTrend_Click()" in module_text

    resolver_pattern = re.compile(
        r"Private\s+Function\s+ResolveExecutablePath\s*\(\s*\)\s+As\s+String.*?End\s+Function",
        flags=re.IGNORECASE | re.DOTALL,
    )
    template_resolver = resolver_pattern.search(template_text)
    built_resolver = resolver_pattern.search(module_text)
    assert template_resolver is not None
    assert built_resolver is not None
    assert r"bin\counter-risk.exe" in built_resolver.group(0)
    assert built_resolver.group(0).encode("utf-8") == template_resolver.group(0).encode("utf-8")


def test_build_xlsm_artifact_raises_for_missing_template(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Template XLSM was not found"):
        xlsm.build_xlsm_artifact(
            template_path=tmp_path / "missing-template.xlsm",
            output_path=tmp_path / "out.xlsm",
            as_of_date=date(2026, 1, 31),
            run_date=datetime(2026, 2, 26, 12, 0, tzinfo=UTC),
            version="1.2.3",
        )


def test_main_builds_xlsm_artifact_from_cli(tmp_path: Path) -> None:
    output_path = tmp_path / "Runner.generated.xlsm"

    result = xlsm.main(
        [
            "--template-path",
            "assets/templates/counter_risk_template.xlsm",
            "--output-path",
            str(output_path),
            "--as-of-date",
            "2026-01-31",
            "--run-date",
            "2026-02-26T12:00:00+00:00",
            "--version",
            "2.0.0",
        ]
    )

    assert result == 0
    assert output_path.is_file()


def test_build_xlsm_artifact_preserves_vba_project_across_version_updates(tmp_path: Path) -> None:
    output_v1 = tmp_path / "Runner.v1.xlsm"
    output_v2 = tmp_path / "Runner.v2.xlsm"

    xlsm.build_xlsm_artifact(
        template_path=Path("assets/templates/counter_risk_template.xlsm"),
        output_path=output_v1,
        as_of_date=date(2026, 1, 31),
        run_date=datetime(2026, 2, 26, 12, 0, tzinfo=UTC),
        version="1.2.3",
    )
    xlsm.build_xlsm_artifact(
        template_path=Path("assets/templates/counter_risk_template.xlsm"),
        output_path=output_v2,
        as_of_date=date(2026, 1, 31),
        run_date=datetime(2026, 2, 26, 12, 0, tzinfo=UTC),
        version="1.2.4",
    )

    with (
        ZipFile(output_v1) as workbook_v1,
        ZipFile(output_v2) as workbook_v2,
        workbook_v1.open("xl/vbaProject.bin") as vba_v1,
        workbook_v2.open("xl/vbaProject.bin") as vba_v2,
    ):
        assert vba_v1.read() == vba_v2.read()

    runner_sheet_v2_xml = _read_zip_text(output_v2, "xl/worksheets/sheet1.xml")
    assert "Run All" in runner_sheet_v2_xml
    assert "Run Ex Trend" in runner_sheet_v2_xml
    assert "Run Trend" in runner_sheet_v2_xml
    assert "Open Output Folder" in runner_sheet_v2_xml


def test_runner_xlsm_manual_macro_verification_doc_is_present_and_actionable() -> None:
    doc_path = Path("docs/runner_xlsm_macro_manual_verification.md")
    content = doc_path.read_text(encoding="utf-8")

    assert doc_path.is_file()
    assert "Manual Macro/Button Check" in content
    assert "Enable Content" in content
    assert "RunAll_Click" in content
    assert "RunExTrend_Click" in content
    assert "RunTrend_Click" in content
    assert "OpenOutputFolder_Click" in content
    assert "Version Bump Regression Check" in content
    assert "--version 1.2.4" in content


def _rewrite_parts(path, replacements):
    with ZipFile(path) as archive:
        parts = [(info, archive.read(info)) for info in archive.infolist()]
    with ZipFile(path, "w") as archive:
        for info, data in parts:
            archive.writestr(info, replacements.get(info.filename, lambda value: value)(data))


def test_config_structural_names_single_quotes_and_unindented_tags(tmp_path):
    from xml.etree import ElementTree as ET

    path = tmp_path / "legacy.xlsm"
    _write_legacy_template(path)
    name = "RunnerConfig_MosersAllPrograms"
    _rewrite_parts(
        path,
        {
            "xl/workbook.xml": lambda data: data.replace(
                b'name="ControlData"', f"name='{name}'".encode()
            )
            .replace(
                b"</workbook>",
                b"<definedNames><definedName name='RunnerConfig_MosersTrend'>Config!$B$6</definedName></definedNames></workbook>",
            )
            .replace(b"  </sheets>", b"</sheets>"),
            "xl/_rels/workbook.xml.rels": lambda data: data.replace(b'"', b"'"),
            "[Content_Types].xml": lambda data: data.replace(b'"', b"'"),
        },
    )
    xlsm.inject_config_sheet(path)
    with ZipFile(path) as archive:
        root = ET.fromstring(archive.read("xl/workbook.xml"))
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    names = root.findall("s:definedNames/s:definedName", ns)
    assert [el.get("name") for el in names].count(name) == 1
    assert [el.get("name") for el in names].count("RunnerConfig_MosersTrend") == 1
    assert len(names) == 7
    assert "Config" in [el.get("name") for el in root.findall("s:sheets/s:sheet", ns)]


@pytest.mark.parametrize(
    "member", ["xl/workbook.xml", "xl/_rels/workbook.xml.rels", "[Content_Types].xml"]
)
def test_config_unsupported_xml_preserves_original_archive(tmp_path, member):
    path = tmp_path / "unsupported.xlsm"
    _write_legacy_template(path)
    _rewrite_parts(path, {member: lambda _: b"<unsupported/>"})
    original = path.read_bytes()
    with pytest.raises(ValueError, match="Unsupported"):
        xlsm.inject_config_sheet(path)
    assert path.read_bytes() == original


def test_config_preserves_occupied_part_and_relationship_ids(tmp_path):
    from xml.etree import ElementTree as ET

    path = tmp_path / "occupied.xlsm"
    _write_legacy_template(path)
    _rewrite_parts(
        path,
        {
            "xl/_rels/workbook.xml.rels": lambda data: data.replace(
                b"</Relationships>",
                b"<Relationship Id='rId3' Target='worksheets/sheet3.xml' Type='custom'/></Relationships>",
            ),
        },
    )
    with ZipFile(path, "a") as archive:
        archive.writestr("xl/worksheets/sheet3.xml", b"preserve occupied part")
        archive.writestr("custom/unrelated.bin", b"preserve unrelated part")
    xlsm.inject_config_sheet(path)
    with ZipFile(path) as archive:
        assert archive.read("xl/worksheets/sheet3.xml") == b"preserve occupied part"
        assert archive.read("custom/unrelated.bin") == b"preserve unrelated part"
        assert "xl/worksheets/sheet4.xml" in archive.namelist()
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    ids = [el.get("Id") for el in rels]
    assert len(set(ids)) == len(ids)
