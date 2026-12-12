"""Validation for Runner VBA launch module source."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from counter_risk.cli import _print_run_folder_data_quality_verdict
from counter_risk.pipeline.run_folder_outputs import (
    rebuild_run_folder_readme_for_authoritative_verdict,
)
from counter_risk.runner_launch import resolve_run_folder_data_quality_color
from scripts import extract_vba_modules


def _module_source() -> str:
    return Path("assets/vba/RunnerLaunch.bas").read_text(encoding="utf-8")


def _runnerlaunch_from_workbook() -> str:
    modules = extract_vba_modules.extract_modules_from_workbook(Path("Runner.xlsm"))
    return modules["RunnerLaunch"]


def test_runner_vba_module_constructs_arguments_from_date_and_mode() -> None:
    module_source = _module_source()

    assert "Public Function BuildRunArguments" in module_source
    assert "BuildCommandArguments(ModeToString(mode), parsedDate, outputDir)" in module_source

    assert "Public Function ResolveOutputDir" in module_source
    assert (
        'configuredOutputRoot = ReadSettingValue("RunnerSetting_OutputRoot", "runs")'
        in module_source
    )
    assert "ResolveOutputRootPath(repoRoot, configuredOutputRoot)" in module_source
    assert "Private Function ResolveOutputRootPath" in module_source
    assert "Private Function IsAbsoluteWindowsPath" in module_source
    assert "BuildRunFolderName(baseName, suffixIndex)" in module_source
    assert 'RUN_FOLDER_FORMAT As String = "yyyy-mm-dd"' in module_source
    assert '" --as-of-date " & QuoteArg(Format$(parsedDate, "yyyy-mm-dd"))' in module_source
    assert '" --settings " & QuoteArg(settingsPath)' in module_source

    assert "Case RunnerModeAllPrograms" in module_source
    assert 'relativeConfig = "config\\all_programs.yml"' in module_source
    assert "Case RunnerModeExTrend" in module_source
    assert 'relativeConfig = "config\\ex_trend.yml"' in module_source
    assert "Case RunnerModeTrend" in module_source
    assert 'relativeConfig = "config\\trend.yml"' in module_source
    assert "Private Function ResolveWorkflowConfigFileForRunnerArguments" in module_source
    assert "Private Function JoinPath" in module_source
    assert "Private Function ResolveBundleRelativePath" in module_source


def test_runner_vba_module_defines_structured_launch_status_and_execution() -> None:
    module_source = _module_source()

    assert "Public Type LaunchStatus" in module_source
    assert "Success As Boolean" in module_source
    assert "ErrorCode As Long" in module_source
    assert "Message As String" in module_source
    assert "Command As String" in module_source
    assert "ExitCode As Long" in module_source

    assert "Public Function BuildCommand" in module_source
    assert "On Error GoTo BuildCommandError" in module_source
    assert "resolvedOutputDir = ResolveOutputDir(repoRoot, selectedDate)" in module_source
    assert 'Set shellObject = CreateObject("WScript.Shell")' in module_source
    assert "shellObject.Run(shellCommand, 0, True)" in module_source
    assert 'WriteStatus "Error"' in module_source
    assert "ResolveSettingsFilePath" in module_source
    assert "BuildSettingsJson" in module_source
    assert "WriteSettingsFile settingsPath, BuildSettingsJson()" in module_source


def test_runner_vba_module_uses_single_shared_builder_for_all_run_modes() -> None:
    module_source = _module_source()

    assert "Public Sub RunAll_Click()" in module_source
    assert 'RunModeClick "All"' in module_source
    assert "Public Sub RunExTrend_Click()" in module_source
    assert 'RunModeClick "ExTrend"' in module_source
    assert "Public Sub RunTrend_Click()" in module_source
    assert 'RunModeClick "Trend"' in module_source

    assert "Private Sub RunModeClick" in module_source
    assert "command = BuildCommand(runMode, selectedDate, outputDir)" in module_source


def test_runner_vba_module_updates_status_before_launch_and_writes_error_result() -> None:
    module_source = _module_source()

    assert 'WriteStatus "Running..."' in module_source
    assert 'WriteStatus "Success"' in module_source
    assert 'WriteStatus "Error"' in module_source
    assert "WriteStatus PRE_LAUNCH_STATUS" in module_source
    assert "WriteStatus POST_LAUNCH_STATUS" in module_source
    assert "WriteStatus COMPLETE_STATUS" in module_source
    assert 'PRE_LAUNCH_STATUS As String = "Launching..."' in module_source
    assert 'POST_LAUNCH_STATUS As String = "Finished"' in module_source
    assert 'COMPLETE_STATUS As String = "Complete"' in module_source
    assert 'WriteResult "Error " & CStr(Err.Number) & ": " & Err.Description' in module_source


def test_runner_vba_open_output_folder_checks_directory_and_reports_missing_path() -> None:
    module_source = _module_source()

    assert "Public Sub OpenOutputFolder_Click()" in module_source
    assert (
        "resolvedPath = ResolveExistingOutputDir(ResolveRepoRoot(), selectedDate)" in module_source
    )
    assert 'missingDirectoryMessage = "Directory not found" & " " & resolvedPath' in module_source
    assert 'missingDirectoryMessage = "Directory not found" & resolvedPath' not in module_source
    assert 'If Dir$(resolvedPath, vbDirectory) = "" Then' in module_source
    assert 'Set fileSystem = CreateObject("Scripting.FileSystemObject")' in module_source
    assert "fileSystem.FolderExists(resolvedPath)" in module_source
    assert "MsgBox missingDirectoryMessage" in module_source
    assert "status = OpenDirectory(resolvedPath)" in module_source


def test_runner_vba_module_has_stub_friendly_shell_and_filesystem_boundaries() -> None:
    module_source = _module_source()

    assert "Private Function ExecuteShellCommand" in module_source
    assert 'CreateObject("WScript.Shell")' in module_source
    assert "Private Function OpenDirectory" in module_source
    assert "Private Function DirectoryExists" in module_source
    assert "Dir$(directoryPath, vbDirectory)" in module_source


def test_runner_vba_module_reads_data_quality_status_and_writes_colored_cell() -> None:
    module_source = _module_source()

    assert 'DQ_STATUS_CELL As String = "B9"' in module_source
    assert "Public Function ReadOverallStatusColor" in module_source
    assert "Private Sub WriteDataQualityStatusCell" in module_source
    assert "Private Sub WriteDataQualityStatus" in module_source
    assert 'summaryPath = outputDir & "\\DATA_QUALITY_SUMMARY.txt"' in module_source
    assert "statusColor = ReadOverallStatusColor(summaryPath)" in module_source
    assert "WriteDataQualityStatusCell statusColor" in module_source
    assert 'cell.Value = "GREEN - Safe to send"' in module_source
    assert 'cell.Value = "YELLOW - Review warnings"' in module_source
    assert 'cell.Value = "RED - Do not send"' in module_source
    assert "cell.Interior.Color = RGB(0, 176, 80)" in module_source
    assert "cell.Interior.Color = RGB(255, 192, 0)" in module_source
    assert "cell.Interior.Color = RGB(255, 0, 0)" in module_source


def test_runner_vba_run_mode_click_writes_data_quality_status_after_success() -> None:
    module_source = _module_source()

    assert "WriteDataQualityStatusForSelectedDate selectedDate" in module_source
    assert "RunModeClickError:" in module_source
    assert module_source.index(
        "WriteDataQualityStatusForSelectedDate selectedDate"
    ) < module_source.index("RunModeClickError:")


def test_runner_vba_module_defines_public_entrypoints() -> None:
    module_source = Path("assets/vba/RunnerLaunch.bas").read_text(encoding="utf-8")

    assert "Public Sub RunAll_Click()" in module_source
    assert "Public Sub RunExTrend_Click()" in module_source
    assert "Public Sub RunTrend_Click()" in module_source
    assert "Public Sub OpenOutputFolder_Click()" in module_source
    assert "Public Sub OpenSummary_Click()" in module_source
    assert "Public Sub OpenManifest_Click()" in module_source
    assert "Public Sub OpenPPTFolder_Click()" in module_source


def test_runner_vba_open_summary_checks_file_and_uses_resolved_summary_path() -> None:
    module_source = _module_source()

    assert "Public Sub OpenSummary_Click()" in module_source
    assert (
        "summaryPath = ResolveDataQualitySummaryPath(ResolveRepoRoot(), selectedDate)"
        in module_source
    )
    assert 'missingSummaryMessage = "Summary not found" & " " & summaryPath' in module_source
    assert "If Not FileExists(summaryPath) Then" in module_source
    assert "status = OpenFile(summaryPath)" in module_source
    assert (
        'ResolveDataQualitySummaryPath = ResolveExistingOutputDir(repoRoot, selectedDate) & "\\DATA_QUALITY_SUMMARY.txt"'
        in module_source
    )
    assert "ResolveManifestPath" in module_source
    assert "ResolvePPTOutputDir" in module_source


def test_runner_vba_run_all_reads_selected_date_and_calls_shared_builder() -> None:
    module_source = _module_source()

    assert "Public Sub RunAll_Click()" in module_source
    assert 'RunModeClick "All"' in module_source


def test_runner_vba_run_ex_trend_reads_selected_date_and_calls_shared_builder() -> None:
    module_source = _module_source()

    assert "Public Sub RunExTrend_Click()" in module_source
    assert 'RunModeClick "ExTrend"' in module_source


def test_runner_vba_run_trend_reads_selected_date_and_calls_shared_builder() -> None:
    module_source = _module_source()

    assert "Public Sub RunTrend_Click()" in module_source
    assert 'RunModeClick "Trend"' in module_source


def test_runner_vba_dry_run_discovery_matches_tk_gui_cli_path() -> None:
    module_source = _module_source()

    assert "Public Sub DryRunDiscovery_Click()" in module_source
    assert "BuildDryRunDiscoveryArguments(selectedDate)" in module_source
    assert "status = ExecuteRunnerCommand(ResolveExecutablePath(), command)" in module_source
    assert "WriteLaunchResult status" in module_source
    assert "Private Function BuildDryRunDiscoveryArguments" in module_source
    assert '" --dry-run-discovery"' in module_source
    assert '" --as-of-month " & QuoteArg(Format$(parsedDate, "yyyy-mm-dd"))' in module_source
    assert '" --settings " & QuoteArg(settingsPath)' in module_source
    assert "WriteSettingsFile settingsPath, BuildSettingsJson()" in module_source
    assert "ResolveConfigPath(RunnerModeAllPrograms)" in module_source


def test_runner_vba_ask_about_directs_operators_to_counter_risk_gui() -> None:
    module_source = _module_source()

    assert "Public Sub AskAbout_Click()" in module_source
    assert "runFolder = ResolveExistingOutputDir(ResolveRepoRoot(), selectedDate)" in module_source
    assert "Use counter-risk gui." in module_source
    assert "MsgBox operatorMessage" in module_source
    assert "WriteResult operatorMessage" in module_source


def test_weekly_review_report_one_final_data_quality_verdict_across_the_monthly_run_surfaces(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module_source = _module_source()
    assert "Private Sub WriteDataQualityStatusForSelectedDate" in module_source
    assert "runFolder = ResolveExistingOutputDir(ResolveRepoRoot(), selectedDate)" in module_source
    assert "WriteDataQualityStatusForSelectedDate selectedDate" in module_source

    fixtures = (
        ("green_run", "GREEN", "GREEN - Safe to send", True),
        ("yellow_run", "YELLOW", "YELLOW - Review warnings", True),
        ("red_run", "RED", "RED - Do not send", False),
    )
    for fixture_name, color, label, expect_send in fixtures:
        source = Path("tests/fixtures/runs") / fixture_name
        run_dir = tmp_path / fixture_name
        shutil.copytree(source, run_dir)
        assert resolve_run_folder_data_quality_color(run_dir) == color
        assert rebuild_run_folder_readme_for_authoritative_verdict(run_dir) is True
        readme = (run_dir / "README.txt").read_text(encoding="utf-8")
        assert f"Data quality: {label}" in readme
        if expect_send:
            assert "Send this file to recipients:" in readme
        else:
            assert "Send this file to recipients:" not in readme

    red_dir = tmp_path / "red_run_cli"
    shutil.copytree(Path("tests/fixtures/runs/red_run"), red_dir)
    _print_run_folder_data_quality_verdict(red_dir)
    cli_output = capsys.readouterr().out
    assert "Data quality: RED - Do not send" in cli_output


def test_runner_workbook_embeds_runnerlaunch_entrypoints_in_vba_project() -> None:
    module_text = _runnerlaunch_from_workbook()

    assert 'Attribute VB_Name = "RunnerLaunch"' in module_text
    assert "Public Sub RunAll_Click()" in module_text
    assert "Public Sub RunExTrend_Click()" in module_text
    assert "Public Sub RunTrend_Click()" in module_text
    assert "Public Sub OpenOutputFolder_Click()" in module_text
    assert "Public Sub OpenManifest_Click()" in module_text
    assert "Public Sub OpenPPTFolder_Click()" in module_text
    assert "Public Sub DryRunDiscovery_Click()" in module_text
    assert "Public Sub AskAbout_Click()" in module_text


def test_actual_module_matches_source_in_both_workbooks() -> None:
    for workbook in ("Runner.xlsm", "assets/templates/counter_risk_template.xlsm"):
        assert (
            extract_vba_modules.extract_modules_from_workbook(Path(workbook))["RunnerLaunch"]
            == _module_source()
        )


def test_runner_vba_executable_resolution_prefers_bundle_bin_with_single_lookup() -> None:
    module_source = _module_source()

    resolver_match = re.search(
        r"Private\s+Function\s+ResolveExecutablePath\s*\(\s*\)\s+As\s+String(?P<body>.*?)End\s+Function",
        module_source,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert resolver_match is not None
    resolver_body = resolver_match.group("body")
    assert "ResolveRepoRoot()" in resolver_body
    bin_pos = resolver_body.find(r"bin\counter-risk.exe")
    file_exists_pos = resolver_body.find("FileExists(")
    dist_pos = resolver_body.find(r"dist\counter-risk.exe")
    assert bin_pos != -1
    assert file_exists_pos != -1
    assert dist_pos != -1
    assert bin_pos < file_exists_pos < dist_pos

    execute_match = re.search(
        r"Public\s+Function\s+ExecuteRunnerCommand\s*\(.*?\)\s+As\s+LaunchStatus(?P<body>.*?)End\s+Function",
        module_source,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert execute_match is not None
    execute_body = execute_match.group("body")
    assert "executablePath = ResolveExecutablePath()" in execute_body
    assert r"dist\counter-risk.exe" not in execute_body

    build_command_match = re.search(
        r"Public\s+Function\s+BuildCommand\s*\(.*?\)\s+As\s+String(?P<body>.*?)End\s+Function",
        module_source,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert build_command_match is not None
    assert (
        "status = ExecuteRunnerCommand(ResolveExecutablePath(), command)"
        in build_command_match.group("body")
    )
    assert module_source.count(r"dist\counter-risk.exe") == 1
