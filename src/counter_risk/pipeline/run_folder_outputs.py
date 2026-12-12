"""Helpers for deterministic run-folder operator-facing output text."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from counter_risk.runner_launch import (
    data_quality_status_label,
    resolve_run_folder_data_quality_color,
)


@dataclass(frozen=True)
class RunFolderReadmePptOutputs:
    """Resolved PPT output paths rendered in the run-folder README."""

    master: Path
    distribution: Path
    distribution_pdf: Path | None = None


@dataclass(frozen=True)
class RunFolderWarningBanner:
    """Warning banner payload rendered in the run-folder README."""

    title: str
    message: str
    report_path: Path | None = None


def build_run_folder_readme_content(
    as_of_date: date,
    ppt_outputs: RunFolderReadmePptOutputs,
    warning_banner: RunFolderWarningBanner | None = None,
    *,
    data_quality_color: str = "",
) -> str:
    """Build README content for PPT-enabled run folders."""

    _ = as_of_date
    master = str(ppt_outputs.master)
    distribution = str(ppt_outputs.distribution)
    distribution_pdf = (
        None if ppt_outputs.distribution_pdf is None else str(ppt_outputs.distribution_pdf)
    )
    withhold_send = data_quality_color.strip().upper() == "RED"
    if withhold_send:
        send_line = (
            "2. Do not send distribution outputs until failing data-quality checks are resolved."
        )
    else:
        send_line = (
            f"2. Send this file to recipients: {distribution_pdf}."
            if distribution_pdf is not None
            else f"2. Send this file to recipients: {distribution}."
        )
    lines = [
        "Counterparty Risk PPT Distribution Guide",
        "",
    ]
    status_label = data_quality_status_label(data_quality_color)
    if status_label:
        lines.append(f"Data quality: {status_label}")
        lines.append("")
    lines.extend(
        [
            f"Maintainer-only file (do not send): {master}",
            f"Recipient file (safe to send): {distribution}",
        ]
    )
    if distribution_pdf is not None:
        lines.append(f"Recipient PDF (preferred when available): {distribution_pdf}")
    lines.extend(
        [
            "",
            "1. Edit only the maintainer Master PPT and keep it inside this run folder.",
            send_line,
            "3. Do not send the Master PPT to recipients.",
        ]
    )

    if warning_banner is not None:
        lines.extend(
            [
                "",
                f"WARNING: {warning_banner.title}",
                warning_banner.message,
            ]
        )
        if warning_banner.report_path is not None:
            lines.append(f"Review breach details: {warning_banner.report_path}")

    return "\n".join(lines) + "\n"


def _limit_warning_banner_for_run_dir(run_dir: Path) -> RunFolderWarningBanner | None:
    csv_path = run_dir / "limit_breaches.csv"
    if not csv_path.is_file():
        return None

    max_severity = "warning"
    row_count = 0
    with csv_path.open("r", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            row_count += 1
            if str(row.get("severity", "")).casefold() == "fail":
                max_severity = "fail"
    if row_count <= 0:
        return None

    plurality = "breach" if row_count == 1 else "breaches"
    title = f"Limit {plurality.capitalize()} Detected ({row_count})"
    message = (
        f"Warning banner: {row_count} configured limit {plurality} were detected "
        f"(highest severity: {max_severity})."
    )
    return RunFolderWarningBanner(
        title=title,
        message=message,
        report_path=Path("limit_breaches.csv"),
    )


def rebuild_run_folder_readme_for_authoritative_verdict(run_dir: Path) -> bool:
    """Rewrite README.txt using the final on-disk data-quality verdict."""

    readme_path = run_dir / "README.txt"
    manifest_path = run_dir / "manifest.json"
    if not readme_path.is_file() or not manifest_path.is_file():
        return False

    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False

    as_of_raw = payload.get("as_of_date")
    if not isinstance(as_of_raw, str):
        return False
    try:
        as_of_date = date.fromisoformat(as_of_raw.strip())
    except ValueError:
        return False

    ppt_outputs_payload = payload.get("ppt_outputs")
    if not isinstance(ppt_outputs_payload, dict):
        return False
    master_meta = ppt_outputs_payload.get("master")
    distribution_meta = ppt_outputs_payload.get("distribution")
    if not isinstance(master_meta, dict) or not isinstance(distribution_meta, dict):
        return False
    master_path = master_meta.get("path")
    distribution_path = distribution_meta.get("path")
    if not isinstance(master_path, str) or not isinstance(distribution_path, str):
        return False

    distribution_pdf: Path | None = None
    distribution_stem = Path(distribution_path).stem
    pdf_candidate = run_dir / f"{distribution_stem}.pdf"
    if pdf_candidate.is_file():
        distribution_pdf = Path(pdf_candidate.name)

    color = resolve_run_folder_data_quality_color(run_dir)
    readme_path.write_text(
        build_run_folder_readme_content(
            as_of_date,
            RunFolderReadmePptOutputs(
                master=Path(master_path),
                distribution=Path(distribution_path),
                distribution_pdf=distribution_pdf,
            ),
            warning_banner=_limit_warning_banner_for_run_dir(run_dir),
            data_quality_color=color,
        ),
        encoding="utf-8",
    )
    return True
