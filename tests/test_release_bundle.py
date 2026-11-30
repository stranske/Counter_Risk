"""Tests for release bundle assembly helpers."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml
from scripts import extract_vba_modules

from counter_risk.build import release
from tests.utils.assertions import assert_numeric_outputs_close


def _make_minimal_xlsm() -> bytes:
    """Return bytes for a minimal valid XLSM (ZIP) with a docProps/core.xml stub."""
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr(
            "docProps/core.xml",
            b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><cp:coreProperties/>',
        )
    return buf.getvalue()


_FORBIDDEN_RUNNER_ENTRYPOINT_PATTERN = re.compile(
    r"\bpython(?:\.exe)?\b|\bpy(?:\.exe)?\b|\.py\b",
    re.IGNORECASE,
)


def _write_fake_repo(root: Path) -> None:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "templates").mkdir(parents=True, exist_ok=True)
    (root / "assets" / "templates").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "fixtures").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "windows").mkdir(parents=True, exist_ok=True)
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "release.spec").write_text("# fake\n", encoding="utf-8")
    (root / "config" / "fixture_replay.yml").write_text("name: fixture\n", encoding="utf-8")
    (root / "templates" / "Monthly Counterparty Exposure Report.pptx").write_bytes(b"ppt-template")
    (root / "assets" / "templates" / "counter_risk_template.xlsm").write_bytes(_make_minimal_xlsm())
    (root / "tests" / "fixtures" / "fixture.xlsx").write_bytes(b"xlsx")
    (root / "tests" / "fixtures" / "fixture.pptx").write_bytes(b"fixture-ppt")
    (root / "scripts" / "windows" / "request_counter_risk_remote.cmd").write_text(
        "@echo off\necho request\n", encoding="utf-8"
    )
    (root / "scripts" / "windows" / "process_counter_risk_remote.cmd").write_text(
        "@echo off\necho process\n", encoding="utf-8"
    )
    (root / "docs" / "remote_trigger_testing.md").write_text(
        "# Remote Trigger Testing\n", encoding="utf-8"
    )
    (root / "run_counter_risk_gui.cmd").write_text("@echo off\necho gui\n", encoding="utf-8")


def _create_fake_built_executable(root: Path, executable_name: str) -> Path:
    executable_path = root / "dist" / "counter-risk" / executable_name
    executable_path.parent.mkdir(parents=True, exist_ok=True)
    executable_path.write_bytes(b"fake-binary")
    return executable_path


def test_read_version_prefers_override(tmp_path: Path) -> None:
    version_file = tmp_path / "VERSION"
    version_file.write_text("0.0.1\n", encoding="utf-8")

    resolved = release.read_version(" 1.2.3 ", version_file)

    assert resolved == "1.2.3"


def test_read_version_uses_file(tmp_path: Path) -> None:
    version_file = tmp_path / "VERSION"
    version_file.write_text("2.3.4\n", encoding="utf-8")

    resolved = release.read_version(None, version_file)

    assert resolved == "2.3.4"


def test_read_version_raises_for_missing_source(tmp_path: Path) -> None:
    version_file = tmp_path / "VERSION"

    with pytest.raises(ValueError, match="Unable to read VERSION file"):
        release.read_version(None, version_file)


def test_assemble_release_creates_versioned_bundle_with_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_version = "9.9.9"
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)

    def _fake_run_pyinstaller(root: Path, spec_path: Path) -> None:
        assert root == repo_root
        assert spec_path == repo_root / "release.spec"
        _create_fake_built_executable(root, release._executable_filename(for_windows=False))

    monkeypatch.setattr(release, "_run_pyinstaller", _fake_run_pyinstaller)

    bundle_dir = release.assemble_release(expected_version, output_dir)

    assert bundle_dir == output_dir / expected_version
    assert (bundle_dir / "VERSION").read_text(encoding="utf-8").strip() == expected_version
    assert (bundle_dir / "config" / "fixture_replay.yml").is_file()
    assert list((bundle_dir / "templates").glob("*.pptx"))
    assert list((bundle_dir / "templates").glob("*.xlsm"))
    assert list((bundle_dir / "fixtures").glob("*.xlsx"))
    assert (bundle_dir / "bin" / "counter-risk").is_file()
    assert (bundle_dir / "run_counter_risk_gui.cmd").is_file()
    runner_text = (bundle_dir / "run_counter_risk.cmd").read_text(encoding="utf-8")
    assert _FORBIDDEN_RUNNER_ENTRYPOINT_PATTERN.search(runner_text) is None
    assert "%~dp0" in runner_text
    assert "%*" in runner_text
    assert (bundle_dir / "README_HOW_TO_RUN.md").is_file()
    assert "How to run" in (bundle_dir / "README_HOW_TO_RUN.md").read_text(encoding="utf-8")

    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == expected_version
    assert manifest["release_name"] == expected_version
    assert manifest["artifacts"]["executable"] == ["bin/counter-risk"]
    assert manifest["artifacts"]["gui_launcher"] == ["run_counter_risk_gui.cmd"]


@pytest.mark.parametrize("runtime_directory", [".", "_internal"])
def test_assemble_release_preserves_complete_collect_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_directory: str
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    executable = _create_fake_built_executable(repo_root, release._executable_filename())
    payload = executable.parent / runtime_directory
    (payload / "config" / "nested").mkdir(parents=True)
    (payload / "templates").mkdir()
    companions = {
        "python-runtime.dll": b"required runtime library",
        "config/nested/settings.yaml": b"mode: packaged\n",
        "templates/report.pptx": b"packaged template",
    }
    for relative, contents in companions.items():
        (payload / relative).write_bytes(contents)
    monkeypatch.setattr(release, "repository_root", lambda: repo_root)
    monkeypatch.setattr(release, "_run_pyinstaller", lambda root, spec: None)

    bundle = release.assemble_release("1.2.3", tmp_path / "release")

    assert (bundle / "bin" / executable.name).read_bytes() == b"fake-binary"
    expected_runtime = set()
    for relative, contents in companions.items():
        copied = bundle / "bin" / runtime_directory / relative
        assert copied.read_bytes() == contents
        expected_runtime.add(str(copied.relative_to(bundle)))
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest["artifacts"]["runtime"]) == expected_runtime
    assert manifest["artifacts"]["executable"] == [str(Path("bin") / executable.name)]


def test_windows_release_smoke_gates_bundle_upload_and_retains_failure_evidence() -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/release.yml").read_text())
    candidate = next(
        step
        for step in workflow["jobs"]["build-windows"]["steps"]
        if step.get("name") == "Stage candidate bundle for isolated smoke"
    )
    assert candidate["with"]["overwrite"] is True
    smoke_job = workflow["jobs"]["smoke-windows"]
    assert smoke_job["needs"] == "build-windows"
    steps = smoke_job["steps"]
    download = next(step for step in steps if "actions/download-artifact@" in step.get("uses", ""))
    assert candidate["with"]["name"] == download["with"]["name"]
    assert "run_attempt" not in download["with"]["name"]
    assert not any(
        step.get("uses", "").startswith(("actions/checkout@", "actions/setup-python@"))
        for step in steps
    )
    smoke_index = next(
        i for i, step in enumerate(steps) if "smoke_assembled_release.ps1" in step.get("run", "")
    )
    bundle_upload_index = next(
        i for i, step in enumerate(steps) if step.get("name") == "Upload bundle artifact"
    )
    smoke = steps[smoke_index]
    assert smoke["shell"] == "pwsh"
    assert smoke_index < bundle_upload_index
    assert not smoke.get("continue-on-error", False)
    assert steps[bundle_upload_index].get("if", "success()") == "success()"
    assert steps[bundle_upload_index]["with"]["overwrite"] is True
    evidence = next(
        step for step in steps if step.get("name") == "Upload executable smoke evidence"
    )
    assert evidence["if"] == "always()"
    assert evidence["with"]["path"] == "release-smoke-evidence/"


def test_create_runner_file_directly_invokes_packaged_executable_only(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)

    runner_path = release._create_runner_file(bundle_dir)
    runner_text = runner_path.read_text(encoding="utf-8")

    assert _FORBIDDEN_RUNNER_ENTRYPOINT_PATTERN.search(runner_text) is None
    assert '"%EXE_PATH%" %*' in runner_text
    assert "counter-risk.exe" in runner_text
    assert "counter-risk" in runner_text


def test_assemble_release_requires_force_for_existing_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)
    monkeypatch.setattr(
        release,
        "_run_pyinstaller",
        lambda root, spec_path: _create_fake_built_executable(
            root, release._executable_filename(for_windows=False)
        ),
    )

    release.assemble_release("1.0.0", output_dir)

    with pytest.raises(ValueError, match="already exists"):
        release.assemble_release("1.0.0", output_dir)


def test_main_accepts_version_and_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)
    monkeypatch.setattr(
        release,
        "_run_pyinstaller",
        lambda root, spec_path: _create_fake_built_executable(
            root, release._executable_filename(for_windows=False)
        ),
    )

    result = release.main(["--version", "3.4.5", "--output-dir", str(output_dir)])
    captured = capsys.readouterr()

    assert result == 0
    assert "Release bundle created at:" in captured.out
    assert (output_dir / "3.4.5" / "manifest.json").is_file()


def test_run_release_uses_version_file_when_override_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_version = "8.8.8"
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    output_dir = tmp_path / "release"
    version_file = tmp_path / "VERSION"
    version_file.write_text(f"{expected_version}\n", encoding="utf-8")

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)
    monkeypatch.setattr(
        release,
        "_run_pyinstaller",
        lambda root, spec_path: _create_fake_built_executable(
            root, release._executable_filename(for_windows=False)
        ),
    )

    bundle_dir = release.run_release(version_file=version_file, output_dir=output_dir)

    assert bundle_dir == output_dir / expected_version
    assert (bundle_dir / "VERSION").read_text(encoding="utf-8").strip() == expected_version
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == expected_version


def test_assemble_release_fails_fast_when_release_spec_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    (repo_root / "release.spec").unlink()
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)

    with pytest.raises(ValueError, match="Missing required PyInstaller spec file"):
        release.assemble_release("1.2.3", output_dir)


def test_assemble_release_fails_when_pyinstaller_output_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)
    monkeypatch.setattr(release, "_run_pyinstaller", lambda root, spec_path: None)

    with pytest.raises(ValueError, match="expected executable was not found"):
        release.assemble_release("2.3.4", output_dir)


def test_assemble_release_fails_on_duplicate_template_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    duplicate_name = "duplicate-template.pptx"
    (repo_root / "templates" / duplicate_name).write_bytes(b"template")
    (repo_root / "tests" / "fixtures" / duplicate_name).write_bytes(b"fixture-template")
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)

    expected_template_path = repo_root / "templates" / duplicate_name
    expected_fixture_path = repo_root / "tests" / "fixtures" / duplicate_name
    with pytest.raises(ValueError) as exc_info:
        release.assemble_release("4.5.6", output_dir)
    message = str(exc_info.value)
    assert "Template filename conflicts detected" in message
    assert duplicate_name in message
    assert str(expected_template_path) in message
    assert str(expected_fixture_path) in message


def test_run_pyinstaller_raises_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    spec_path = repo_root / "release.spec"
    spec_path.write_text("# fake\n", encoding="utf-8")

    def _failed_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["pyinstaller", "-y", str(spec_path)],
            returncode=2,
            stdout="build log",
            stderr="error log",
        )

    monkeypatch.setattr(subprocess, "run", _failed_run)
    caplog.set_level("INFO")

    with pytest.raises(ValueError, match="PyInstaller failed with exit code 2"):
        release._run_pyinstaller(repo_root, spec_path)
    assert "PyInstaller completed with exit code 2" in caplog.text
    assert "PyInstaller stdout:\nbuild log" in caplog.text
    assert "PyInstaller stderr:\nerror log" in caplog.text
    assert f"PyInstaller build failed for spec '{spec_path}'" in caplog.text


def test_run_pyinstaller_logs_streams_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    spec_path = repo_root / "release.spec"
    spec_path.write_text("# fake\n", encoding="utf-8")

    def _successful_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["pyinstaller", "-y", str(spec_path)],
            returncode=0,
            stdout="success build log",
            stderr="warning log",
        )

    monkeypatch.setattr(subprocess, "run", _successful_run)
    caplog.set_level("INFO")

    release._run_pyinstaller(repo_root, spec_path)
    assert "PyInstaller completed with exit code 0" in caplog.text
    assert "PyInstaller stdout:\nsuccess build log" in caplog.text
    assert "PyInstaller stderr:\nwarning log" in caplog.text


def test_validate_version_manifest_consistency_raises_on_mismatch(tmp_path: Path) -> None:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (bundle_dir / "manifest.json").write_text(
        json.dumps({"version": "9.9.9"}, indent=2) + "\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="Release metadata mismatch"):
        release._validate_version_manifest_consistency(bundle_dir)


@pytest.mark.skipif(sys.platform.startswith("win"), reason="shell-script executable test")
def test_release_bundle_executable_runs_fixture_replay_and_matches_numeric_fixture_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    numeric_payload = {"values": [12.5, 7.25, 100.0, -5.5], "summary": {"net": 114.25}}
    fixture_json = repo_root / "tests" / "fixtures" / "fixture.json"
    fixture_json.write_text(json.dumps(numeric_payload) + "\n", encoding="utf-8")
    (repo_root / "config" / "fixture_replay.yml").write_text(
        "\n".join(
            [
                "as_of_date: 2025-12-31",
                "mosers_all_programs_xlsx: fixtures/fixture.json",
                "mosers_ex_trend_xlsx: fixtures/fixture.json",
                "mosers_trend_xlsx: fixtures/fixture.json",
                "hist_all_programs_3yr_xlsx: fixtures/fixture.json",
                "hist_ex_llc_3yr_xlsx: fixtures/fixture.json",
                "hist_llc_3yr_xlsx: fixtures/fixture.json",
                "monthly_pptx: fixtures/fixture.json",
                "output_root: fixture-run-output",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    output_dir = tmp_path / "release"
    run_output = tmp_path / "bundle-run-output"

    executable_name = release._executable_filename(for_windows=False)
    dist_executable = _create_fake_built_executable(repo_root, executable_name)
    dist_executable.write_text(
        f'#!/usr/bin/env bash\nexec "{sys.executable}" -m counter_risk.cli "$@"\n',
        encoding="utf-8",
    )
    dist_executable.chmod(0o755)

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)
    monkeypatch.setattr(release, "_run_pyinstaller", lambda root, spec_path: None)

    bundle_dir = release.assemble_release("6.7.8", output_dir)

    bundled_executable = bundle_dir / "bin" / executable_name
    config_path = bundle_dir / "config" / "fixture_replay.yml"
    env = os.environ.copy()
    src_path = Path(__file__).resolve().parents[1] / "src"
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{src_path}:{existing_pythonpath}" if existing_pythonpath else str(src_path)
    )

    run_result = subprocess.run(
        [
            str(bundled_executable),
            "run",
            "--fixture-replay",
            "--config",
            str(config_path),
            "--output-dir",
            str(run_output),
        ],
        cwd=bundle_dir,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert run_result.returncode == 0, run_result.stderr

    expected_fixture = repo_root / "tests" / "fixtures" / "fixture.json"
    actual_fixture = run_output / "fixture.json"
    expected_numeric_values = json.loads(expected_fixture.read_text(encoding="utf-8"))
    actual_numeric_values = json.loads(actual_fixture.read_text(encoding="utf-8"))
    assert_numeric_outputs_close(
        actual_numeric_values,
        expected_numeric_values,
        abs_tol=1e-9,
        rel_tol=1e-9,
    )


def test_build_runner_xlsm_produces_bundle_artifact(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / "assets" / "templates").mkdir(parents=True, exist_ok=True)
    (repo_root / "assets" / "templates" / "counter_risk_template.xlsm").write_bytes(
        _make_minimal_xlsm()
    )
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)

    result = release._build_runner_xlsm(repo_root, bundle_dir, "1.2.3")

    assert len(result) == 1
    assert result[0] == bundle_dir / "counter_risk_runner.xlsm"
    assert result[0].is_file()
    # Confirm version metadata was injected (file is a valid ZIP)
    with ZipFile(result[0]) as zf:
        core_xml = zf.read("docProps/core.xml").decode("utf-8")
    assert "1.2.3" in core_xml


def test_build_runner_xlsm_raises_when_template_missing(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValueError, match="Required XLSM template not found"):
        release._build_runner_xlsm(repo_root, bundle_dir, "1.0.0")


def test_copy_remote_scripts_copies_both_cmd_files(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    scripts_dir = repo_root / "scripts" / "windows"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / "request_counter_risk_remote.cmd").write_text(
        "@echo request\n", encoding="utf-8"
    )
    (scripts_dir / "process_counter_risk_remote.cmd").write_text(
        "@echo process\n", encoding="utf-8"
    )
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)

    result = release._copy_remote_scripts(repo_root, bundle_dir)

    names = {p.name for p in result}
    assert "request_counter_risk_remote.cmd" in names
    assert "process_counter_risk_remote.cmd" in names
    for p in result:
        assert p.parent == bundle_dir


def test_assemble_release_includes_runner_xlsm_and_remote_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)
    monkeypatch.setattr(
        release,
        "_run_pyinstaller",
        lambda root, spec_path: _create_fake_built_executable(
            root, release._executable_filename(for_windows=False)
        ),
    )

    bundle_dir = release.assemble_release("2.0.0", output_dir)

    assert (bundle_dir / "counter_risk_runner.xlsm").is_file()
    assert (bundle_dir / "request_counter_risk_remote.cmd").is_file()
    assert (bundle_dir / "process_counter_risk_remote.cmd").is_file()
    assert (bundle_dir / "remote_trigger_testing.md").is_file()
    assert (bundle_dir / "run_counter_risk_gui.cmd").is_file()

    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["artifacts"]["runner_xlsm"] == ["counter_risk_runner.xlsm"]
    assert manifest["artifacts"]["gui_launcher"] == ["run_counter_risk_gui.cmd"]
    assert "request_counter_risk_remote.cmd" in manifest["artifacts"]["remote_scripts"][0]
    assert "process_counter_risk_remote.cmd" in manifest["artifacts"]["remote_scripts"][1]


def test_assemble_release_fails_fast_when_xlsm_template_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    (repo_root / "assets" / "templates" / "counter_risk_template.xlsm").unlink()
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)

    with pytest.raises(ValueError, match="Required XLSM template not found"):
        release.assemble_release("3.0.0", output_dir)


def _assert_embedded_resolver_targets_release_bin(
    workbook_path: Path, bundle_dir: Path, manifest_executables: list[str]
) -> None:
    modules = extract_vba_modules.extract_modules_from_workbook(workbook_path)
    runner_launch_source = modules["RunnerLaunch"]
    resolver_match = re.search(
        r"Private\s+Function\s+ResolveExecutablePath\s*\(\s*\)\s+As\s+String(?P<body>.*?)End\s+Function",
        runner_launch_source,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert (
        resolver_match is not None
    ), f"ResolveExecutablePath not found in embedded RunnerLaunch ({workbook_path})"

    code_lines = [
        line
        for line in resolver_match.group("body").splitlines()
        if not line.lstrip().startswith("'")
    ]
    resolver_code = "\n".join(code_lines)
    candidate_paths = re.findall(
        r'"\\?([^"\r\n]*counter-risk\.exe)"',
        resolver_code,
        flags=re.IGNORECASE,
    )
    assert (
        candidate_paths
    ), f"ResolveExecutablePath must reference counter-risk.exe ({workbook_path})"

    normalized_candidates = [path.replace("\\", "/") for path in candidate_paths]
    first_candidate = normalized_candidates[0]

    assert first_candidate == "bin/counter-risk.exe"
    assert normalized_candidates == ["bin/counter-risk.exe", "dist/counter-risk.exe"]
    assert manifest_executables == [first_candidate]

    bin_pos = resolver_code.lower().find(r"bin\counter-risk.exe")
    file_exists_pos = resolver_code.find("FileExists(")
    dist_pos = resolver_code.lower().find(r"dist\counter-risk.exe")
    assert 0 <= bin_pos < file_exists_pos < dist_pos, (
        "ResolveExecutablePath must check bin\\counter-risk.exe via FileExists "
        f"before falling back to dist\\counter-risk.exe ({workbook_path})"
    )
    assert (bundle_dir / first_candidate).is_file()
    assert not (bundle_dir / "dist").exists()

    execute_match = re.search(
        r"Public\s+Function\s+ExecuteRunnerCommand\s*\(.*?\)\s+As\s+LaunchStatus(?P<body>.*?)End\s+Function",
        runner_launch_source,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert (
        execute_match is not None
    ), f"ExecuteRunnerCommand not found in embedded RunnerLaunch ({workbook_path})"
    execute_body = execute_match.group("body")
    assert "executablePath = ResolveExecutablePath()" in execute_body
    assert r"dist\counter-risk.exe" not in execute_body


def test_embedded_resolver_targets_release_bin_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_repo_root = Path(__file__).resolve().parents[1]
    real_template = source_repo_root / "assets" / "templates" / "counter_risk_template.xlsm"
    real_runner = source_repo_root / "Runner.xlsm"
    repo_root = tmp_path / "repo"
    _write_fake_repo(repo_root)
    shutil.copy2(real_template, repo_root / "assets" / "templates" / "counter_risk_template.xlsm")
    output_dir = tmp_path / "release"

    monkeypatch.setattr(release, "repository_root", lambda: repo_root)
    monkeypatch.setattr(
        release,
        "_executable_filename",
        lambda *, for_windows=None: "counter-risk.exe",
    )
    monkeypatch.setattr(
        release,
        "_run_pyinstaller",
        lambda root, spec_path: _create_fake_built_executable(root, "counter-risk.exe"),
    )

    bundle_dir = release.assemble_release("1.2.3", output_dir)
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_executables = [
        entry.replace("\\", "/") for entry in manifest["artifacts"]["executable"]
    ]

    for workbook_path in (bundle_dir / "counter_risk_runner.xlsm", real_runner):
        _assert_embedded_resolver_targets_release_bin(
            workbook_path, bundle_dir, manifest_executables
        )
